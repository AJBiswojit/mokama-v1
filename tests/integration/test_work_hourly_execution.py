"""Prompt 16 hourly work execution integration tests on real PostgreSQL.

Every test here targets one binding correction from the Prompt 16 audit
(D-1 … D-18) or one owner decision (O1A, O2A, O3A, O4A, O5', O7A, O8A) so the
regression matrix in the implementation report is backed by an executing test,
not by a code-reading claim.
"""

from __future__ import annotations

import datetime as dt
import uuid
from decimal import Decimal
from typing import Any

import pytest
from app.core.errors import Conflict, Forbidden
from app.core.uow import UnitOfWork
from app.db.models.jobs import BookingAssignment, Job
from app.db.models.payments import (
    EscrowTranche,
    ExternalPaymentRecord,
    FundingOrder,
    PaymentAccount,
    PaymentCapture,
    PaymentOperation,
)
from app.db.models.trust_ops import AuditLog, HonourEvent, OutboxEvent, ScheduledAction
from app.db.models.work import (
    HourlyAdditionalWorkAuthorization,
    HourlyAttendanceCorrection,
    HourlySession,
    HourlySessionEvent,
    WageProposal,
)
from app.modules.scheduler import service as scheduler
from app.modules.work import bootstrap as work_bootstrap
from app.modules.work import hourly_lifecycle
from app.modules.work.repository import lock_hourly_chain
from sqlalchemy import select

from tests.integration.discovery_support import StubSettings
from tests.integration.requests_support import make_employer, make_worker, reference_data

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _isolate(truncate_tables: None) -> None:
    """Every test starts from an empty schema (real migrations, no leakage)."""
    return None


UTC = dt.UTC
START = dt.datetime(2026, 12, 28, 3, 30, 0, tzinfo=UTC)  # 09:00 Asia/Kolkata
END = dt.datetime(2026, 12, 28, 7, 30, 0, tzinfo=UTC)  # 13:00 Asia/Kolkata
RATE = 10_000  # ₹100.00/hr
FUNDED_MINUTES = 240
BASE_AMOUNT = 40_000


def _settings(**overrides: Any) -> StubSettings:
    """Synthetic policy fixtures, never an invented statutory rate (O1A)."""
    return StubSettings(**{"WAGE_FLOOR_PER_HOUR_PAISE": 5_000, **overrides})


async def _seed_hourly(
    sessionmaker: Any,
    *,
    payment_mode: str = "RECORD_ONLY",
    start_at: dt.datetime = START,
    end_at: dt.datetime = END,
    rate: int = RATE,
    fund: bool = False,
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID]:
    ref = await reference_data(sessionmaker)
    employer_info = await make_employer(sessionmaker, now=start_at - dt.timedelta(days=1), refs=ref)
    worker_info = await make_worker(sessionmaker, now=start_at - dt.timedelta(days=1), refs=ref)
    employer = employer_info[0] if isinstance(employer_info, tuple) else employer_info.id
    worker = worker_info[0] if isinstance(worker_info, tuple) else worker_info.id
    async with UnitOfWork(sessionmaker) as uow:
        from app.db.models.identity import EmployerProfile

        employer_profile_id = await uow.session.scalar(
            select(EmployerProfile.id).where(EmployerProfile.user_id == employer)
        )
        assert employer_profile_id is not None
        max_hours = Decimal(int((end_at - start_at).total_seconds() // 3600))
        job = Job(
            id=uuid.uuid4(),
            code=f"JB-{uuid.uuid4().hex[:8].upper()}",
            employer_id=employer,
            employer_profile_id=employer_profile_id,
            trade_id=ref["trade"],
            state_id=ref["state"],
            district_id=ref["district"],
            block_id=ref["block"],
            title="Hourly test job",
            job_type="per_hour",
            status="BOOKED",
            start_date=start_at.date(),
            end_date=end_at.date(),
            days_count=None,
            max_hours=max_hours,
            start_time=dt.time(9, 0),
            shift_end_time=dt.time(13, 0),
            time_zone="Asia/Kolkata",
            rate_per_hour_paise=rate,
            address_text="Test site",
            description="Hourly test job description",
            created_at=start_at - dt.timedelta(days=1),
            updated_at=start_at - dt.timedelta(days=1),
        )
        uow.session.raw.add(job)
        await uow.session.flush()
        assignment = BookingAssignment(
            id=uuid.uuid4(),
            job_id=job.id,
            employer_id=employer,
            worker_id=worker,
            payment_mode=payment_mode,
            provider="mock" if payment_mode == "ESCROW" else None,
            status="booked",
            accepted_at=start_at - dt.timedelta(days=1),
            booking_deadline=start_at - dt.timedelta(hours=1),
            terms_snapshot={
                "no_show_declare_seconds": 14400,
                "no_show_reminder_seconds": 7200,
                "order_ttl_seconds": 1800,
                "funding_window_seconds": 7200,
            },
            created_at=start_at - dt.timedelta(days=1),
            updated_at=start_at - dt.timedelta(days=1),
        )
        uow.session.raw.add(assignment)
        await uow.session.flush()
        rows = await work_bootstrap.bootstrap(
            uow.session,
            job=job,
            assignment=assignment,
            now=start_at - dt.timedelta(days=1),
        )
        assert len(rows) == 1
        hourly = rows[0]
        assert isinstance(hourly, HourlySession)
    job_id = job.id
    hourly_id = hourly.id
    assignment_id = assignment.id
    if fund:
        await _fund_base(
            sessionmaker,
            assignment_id=assignment_id,
            session_id=hourly_id,
            worker_id=worker,
            amount=BASE_AMOUNT,
            now=start_at - dt.timedelta(hours=2),
        )
    return employer, worker, job_id, hourly_id


async def _fund_base(
    sessionmaker: Any,
    *,
    assignment_id: uuid.UUID,
    session_id: uuid.UUID,
    worker_id: uuid.UUID,
    amount: int,
    now: dt.datetime,
) -> uuid.UUID:
    """Create the funded base principal + capture exactly as Prompt 14 would."""
    async with UnitOfWork(sessionmaker) as uow:
        uow.session.raw.add(
            PaymentAccount(
                user_id=worker_id,
                provider="mock",
                provider_account_id=f"account:{worker_id}",
                payout_type="upi",
                masked_identifier="****23",
                kyc_status="verified",
                verified_at=now,
            )
        )
        tranche = EscrowTranche(
            assignment_id=assignment_id,
            payment_mode="ESCROW",
            work_day_id=None,
            session_id=session_id,
            kind="hourly",
            amount_paise=amount,
            platform_fee_paise=0,
            gateway_fee_paise=0,
            status="PENDING_FUNDING",
            funding_deadline=now + dt.timedelta(hours=2),
            created_at=now,
            updated_at=now,
        )
        uow.session.raw.add(tranche)
        await uow.session.flush()
        order = FundingOrder(
            tranche_id=tranche.id,
            assignment_id=assignment_id,
            provider="mock",
            attempt_no=1,
            expected_paise=amount,
            currency="INR",
            expires_at=now + dt.timedelta(minutes=30),
            status="CAPTURED",
            created_at=now,
            updated_at=now,
        )
        uow.session.raw.add(order)
        await uow.session.flush()
        uow.session.raw.add(
            PaymentCapture(
                funding_order_id=order.id,
                tranche_id=tranche.id,
                assignment_id=assignment_id,
                provider="mock",
                provider_payment_id=f"pay:{tranche.id}",
                actual_paise=amount,
                currency="INR",
                captured_at=now,
                disposition="APPLIED",
            )
        )
        tranche.status = "FUNDED"
        tranche.funded_at = now
        tranche.updated_at = now
        tranche_id = tranche.id
    return tranche_id


async def _rows(sessionmaker: Any, statement: Any) -> list[Any]:
    rows: list[Any] = []
    async with UnitOfWork(sessionmaker) as uow:
        rows = list((await uow.session.execute(statement)).scalars().all())
    return rows


async def _session_row(sessionmaker: Any, session_id: uuid.UUID) -> HourlySession:
    row: HourlySession
    async with UnitOfWork(sessionmaker) as uow:
        row = await uow.session.raw.get_one(HourlySession, session_id)
    return row


async def _clock(
    sessionmaker: Any, session_id: uuid.UUID, worker: uuid.UUID, *times: dt.datetime
) -> None:
    actor, out = times[0], times[-1]
    async with UnitOfWork(sessionmaker) as uow:
        await hourly_lifecycle.clock_in(
            uow.session, session_id=session_id, actor_id=worker, now=actor
        )
    async with UnitOfWork(sessionmaker) as uow:
        await hourly_lifecycle.clock_out(
            uow.session, session_id=session_id, actor_id=worker, now=out
        )


# ---------------------------------------------------------------------------
# D-1: the funding anchor is immutable; clock-out records attendance only
# ---------------------------------------------------------------------------


async def test_clock_out_never_rewrites_the_funding_anchor(sessionmaker: Any) -> None:
    _employer, worker, _job_id, session_id = await _seed_hourly(sessionmaker)

    async with UnitOfWork(sessionmaker) as uow:
        await hourly_lifecycle.clock_in(
            uow.session, session_id=session_id, actor_id=worker, now=START
        )
    out_at = START + dt.timedelta(minutes=60, seconds=30)  # 60m30s -> 61 ROUND_HALF_UP
    async with UnitOfWork(sessionmaker) as uow:
        view = await hourly_lifecycle.clock_out(
            uow.session, session_id=session_id, actor_id=worker, now=out_at
        )
    row = await _session_row(sessionmaker, session_id)
    # Funding anchor untouched (D-1), attendance + O3A payable recorded instead.
    assert row.computed_amount_paise == BASE_AMOUNT
    assert row.worked_minutes == 61
    assert row.payable_minutes == 61
    assert view["worked_minutes"] == 61
    assert view["computed_amount_paise"] == BASE_AMOUNT
    assert view["funded_minutes"] == FUNDED_MINUTES

    event = (
        await _rows(
            sessionmaker,
            select(HourlySessionEvent).where(
                HourlySessionEvent.event_key == f"hourly:{session_id}:clock_out"
            ),
        )
    )[0]
    # O2A: structured provenance, not free text only.
    assert event.evidence is not None
    assert event.evidence["worked_minutes"] == 61
    assert event.evidence["payable_minutes"] == 61
    assert event.evidence["session_id"] == str(session_id)


# ---------------------------------------------------------------------------
# O3A: payable commencement is max(scheduled_start, clock_in)
# ---------------------------------------------------------------------------


async def test_early_arrival_is_preserved_but_paid_from_scheduled_start(
    sessionmaker: Any,
) -> None:
    _employer, worker, _job_id, session_id = await _seed_hourly(sessionmaker)
    early = START - dt.timedelta(minutes=30)
    async with UnitOfWork(sessionmaker) as uow:
        await hourly_lifecycle.clock_in(
            uow.session, session_id=session_id, actor_id=worker, now=early
        )
    out_at = START + dt.timedelta(minutes=60)
    async with UnitOfWork(sessionmaker) as uow:
        view = await hourly_lifecycle.clock_out(
            uow.session, session_id=session_id, actor_id=worker, now=out_at
        )
    # 90 recorded minutes, 60 payable minutes; the 30 early minutes stay visible.
    assert view["worked_minutes"] == 90
    assert view["payable_minutes"] == 60
    assert Decimal(view["early_arrival_seconds"]) == Decimal(1800)
    async with UnitOfWork(sessionmaker) as uow:
        approved = await hourly_lifecycle.approve(
            uow.session,
            session_id=session_id,
            actor_id=None,
            actor_type="system",
            now=out_at + dt.timedelta(minutes=5),
            settings=_settings(),
        )
    assert approved["status"] == "AUTO_APPROVED"
    assert approved["approved_minutes"] == 60
    assert approved["final_amount_paise"] == 10_000


# ---------------------------------------------------------------------------
# D-3: ESCROW clock-in requires a funded base principal
# ---------------------------------------------------------------------------


async def test_clock_in_requires_funded_base_principal(sessionmaker: Any) -> None:
    _employer, worker, _job_id, session_id = await _seed_hourly(sessionmaker, payment_mode="ESCROW")
    async with UnitOfWork(sessionmaker) as uow:
        with pytest.raises(Conflict) as raised:
            await hourly_lifecycle.clock_in(
                uow.session, session_id=session_id, actor_id=worker, now=START
            )
    assert raised.value.details["reason"] == "session_not_funded"


# ---------------------------------------------------------------------------
# D-2 + D-1 (ESCROW): approval settles from the immutable anchor
# ---------------------------------------------------------------------------


async def test_escrow_approval_releases_from_the_anchor_and_refunds_the_rest(
    sessionmaker: Any,
) -> None:
    _employer, worker, job_id, session_id = await _seed_hourly(
        sessionmaker, payment_mode="ESCROW", fund=True
    )
    async with UnitOfWork(sessionmaker) as uow:
        await hourly_lifecycle.clock_in(
            uow.session, session_id=session_id, actor_id=worker, now=START
        )
    out_at = START + dt.timedelta(minutes=45)
    async with UnitOfWork(sessionmaker) as uow:
        await hourly_lifecycle.clock_out(
            uow.session, session_id=session_id, actor_id=worker, now=out_at
        )
    employer = await _session_row(sessionmaker, session_id)
    async with UnitOfWork(sessionmaker) as uow:
        assignment = await uow.session.raw.get_one(BookingAssignment, employer.assignment_id)
        employer_id = assignment.employer_id
    async with UnitOfWork(sessionmaker) as uow:
        view = await hourly_lifecycle.approve(
            uow.session,
            session_id=session_id,
            actor_id=employer_id,
            actor_type="employer",
            now=out_at + dt.timedelta(minutes=10),
            settings=_settings(),
        )
    assert view["status"] == "APPROVED"
    assert view["approved_minutes"] == 45
    assert view["final_amount_paise"] == 7_500
    assert view["payment_state"] == "PENDING"

    async with UnitOfWork(sessionmaker) as uow:
        tranche = await uow.session.scalar(
            select(EscrowTranche).where(
                EscrowTranche.session_id == session_id, EscrowTranche.kind == "hourly"
            )
        )
        assert tranche is not None
        assert tranche.status == "RELEASING"
        operations = (
            (
                await uow.session.execute(
                    select(PaymentOperation).where(PaymentOperation.tranche_id == tranche.id)
                )
            )
            .scalars()
            .all()
        )
        kinds = {row.kind for row in operations}
        assert kinds == {"RELEASE", "REFUND"}
        release = next(row for row in operations if row.kind == "RELEASE")
        assert release.requested_amount_paise == 7_500
        refund = next(row for row in operations if row.kind == "REFUND")
        assert refund.requested_amount_paise == BASE_AMOUNT - 7_500
        job_row = await uow.session.raw.get_one(Job, job_id)
        assert job_row.id == job_id


# ---------------------------------------------------------------------------
# D-5 / D-6 / O7A: approved minutes are bounded and never double-deducted
# ---------------------------------------------------------------------------


async def test_accepted_reduction_is_applied_once(sessionmaker: Any) -> None:
    _employer, worker, _job_id, session_id = await _seed_hourly(sessionmaker)
    await _clock(sessionmaker, session_id, worker, START, START + dt.timedelta(minutes=60))
    employer_id = (await _session_row(sessionmaker, session_id)).job_id
    async with UnitOfWork(sessionmaker) as uow:
        job_row = await uow.session.raw.get_one(Job, employer_id)
        employer = job_row.employer_id
    async with UnitOfWork(sessionmaker) as uow:
        proposal = await hourly_lifecycle.propose_wage_adjustment(
            uow.session,
            session_id=session_id,
            actor_id=employer,
            kind="reduce",
            proposed_minutes=30,
            amount_paise=5_000,
            reason="Agreed half hour",
            now=START + dt.timedelta(minutes=65),
            settings=_settings(),
        )
        proposal_id = uuid.UUID(proposal["id"])
    async with UnitOfWork(sessionmaker) as uow:
        accepted = await hourly_lifecycle.respond_wage_proposal(
            uow.session,
            proposal_id=proposal_id,
            actor_id=worker,
            accept=True,
            now=START + dt.timedelta(minutes=70),
            settings=_settings(),
        )
    # D-5: accepting a reduction records the ceiling, it does not also deduct money.
    assert accepted["status"] == "ACCEPTED"
    assert accepted["wage_adjustment_paise"] == 0
    async with UnitOfWork(sessionmaker) as uow:
        view = await hourly_lifecycle.approve(
            uow.session,
            session_id=session_id,
            actor_id=employer,
            actor_type="employer",
            now=START + dt.timedelta(minutes=75),
            approved_minutes=30,
            settings=_settings(),
        )
    # 60 recorded minutes, 30 approved: exactly 5_000 paise, not 0 and not 10_000.
    assert view["approved_minutes"] == 30
    assert view["final_amount_paise"] == 5_000


async def test_approval_can_never_exceed_recorded_payable_work(sessionmaker: Any) -> None:
    _employer, worker, _job_id, session_id = await _seed_hourly(sessionmaker)
    await _clock(sessionmaker, session_id, worker, START, START + dt.timedelta(minutes=60))
    async with UnitOfWork(sessionmaker) as uow:
        job_row = await uow.session.raw.get_one(
            Job, (await uow.session.raw.get_one(HourlySession, session_id)).job_id
        )
        employer = job_row.employer_id
    async with UnitOfWork(sessionmaker) as uow:
        with pytest.raises(Conflict) as raised:
            await hourly_lifecycle.approve(
                uow.session,
                session_id=session_id,
                actor_id=employer,
                actor_type="employer",
                now=START + dt.timedelta(minutes=65),
                approved_minutes=240,
                settings=_settings(),
            )
    assert raised.value.details["reason"] == "approved_minutes_exceed_work"


async def test_unilateral_reduction_is_refused(sessionmaker: Any) -> None:
    _employer, worker, _job_id, session_id = await _seed_hourly(sessionmaker)
    await _clock(sessionmaker, session_id, worker, START, START + dt.timedelta(minutes=60))
    async with UnitOfWork(sessionmaker) as uow:
        job_row = await uow.session.raw.get_one(
            Job, (await uow.session.raw.get_one(HourlySession, session_id)).job_id
        )
        employer = job_row.employer_id
    async with UnitOfWork(sessionmaker) as uow:
        with pytest.raises(Conflict) as raised:
            await hourly_lifecycle.approve(
                uow.session,
                session_id=session_id,
                actor_id=employer,
                actor_type="employer",
                now=START + dt.timedelta(minutes=65),
                approved_minutes=30,
                settings=_settings(),
            )
    assert raised.value.details["reason"] == "unilateral_reduction_forbidden"


# ---------------------------------------------------------------------------
# D-7 / D-10: no-show refunds the principal, records Honour, arms the timer
# ---------------------------------------------------------------------------


async def test_no_show_refunds_principal_and_records_full_consequences(
    sessionmaker: Any,
) -> None:
    _employer, worker, _job_id, session_id = await _seed_hourly(
        sessionmaker, payment_mode="ESCROW", fund=True
    )
    async with UnitOfWork(sessionmaker) as uow:
        with pytest.raises(Conflict):
            await hourly_lifecycle.declare_no_show(
                uow.session,
                session_id=session_id,
                actor_id=None,
                actor_type="system",
                now=START + dt.timedelta(hours=2),
                settings=_settings(),
            )
    async with UnitOfWork(sessionmaker) as uow:
        view = await hourly_lifecycle.declare_no_show(
            uow.session,
            session_id=session_id,
            actor_id=None,
            actor_type="system",
            now=END,
            settings=_settings(),
        )
    assert view["status"] == "NO_SHOW"
    assert view["no_show_declared_at"] == END.isoformat()

    async with UnitOfWork(sessionmaker) as uow:
        tranche = await uow.session.scalar(
            select(EscrowTranche).where(
                EscrowTranche.session_id == session_id, EscrowTranche.kind == "hourly"
            )
        )
        assert tranche is not None
        assert tranche.released_to_worker_paise == 0
        operations = (
            (
                await uow.session.execute(
                    select(PaymentOperation).where(
                        PaymentOperation.tranche_id == tranche.id,
                        PaymentOperation.kind == "REFUND",
                    )
                )
            )
            .scalars()
            .all()
        )
        assert operations and operations[0].requested_amount_paise == BASE_AMOUNT
    honour = await _rows(
        sessionmaker,
        select(HonourEvent).where(
            HonourEvent.assignment_id
            == (await _session_row(sessionmaker, session_id)).assignment_id
        ),
    )
    assert [row.event_type for row in honour] == ["worker_no_show"]
    assert honour[0].user_id == worker
    timers = await _rows(
        sessionmaker,
        select(ScheduledAction).where(
            ScheduledAction.entity_id == session_id,
            ScheduledAction.action_type == "NO_SHOW_DECISION_EXPIRE",
        ),
    )
    assert len(timers) == 1
    notifications = await _rows(
        sessionmaker,
        select(OutboxEvent).where(
            OutboxEvent.event_type == "work.no_show_declared",
            OutboxEvent.aggregate_id == session_id,
        ),
    )
    assert len(notifications) == 2


# ---------------------------------------------------------------------------
# D-8: the reminder is a durable worker notification, never a silent marker
# ---------------------------------------------------------------------------


async def test_clock_out_reminder_notifies_and_overdue_escalates(sessionmaker: Any) -> None:
    _employer, worker, _job_id, session_id = await _seed_hourly(sessionmaker)
    async with UnitOfWork(sessionmaker) as uow:
        await hourly_lifecycle.clock_in(
            uow.session, session_id=session_id, actor_id=worker, now=START
        )
    async with UnitOfWork(sessionmaker) as uow:
        await hourly_lifecycle.clock_out_reminder(uow.session, session_id=session_id, now=END)
    notifications = await _rows(
        sessionmaker,
        select(OutboxEvent).where(
            OutboxEvent.event_type == "work.clock_out_reminder",
            OutboxEvent.aggregate_id == session_id,
        ),
    )
    employer_id = await _employer_of(sessionmaker, session_id)
    assert {row.payload["user_id"] for row in notifications} == {
        str(worker),
        str(employer_id),
    }
    async with UnitOfWork(sessionmaker) as uow:
        view = await hourly_lifecycle.clock_out_overdue(
            uow.session, session_id=session_id, now=END + dt.timedelta(hours=24)
        )
    assert view["status"] == "CLOCKED_IN"
    assert view["response_overdue"] is True
    # No clock-out timestamp is ever invented.
    assert view["clock_out_at"] is None
    keys = {
        row.event_key
        for row in await _rows(
            sessionmaker,
            select(HourlySessionEvent).where(HourlySessionEvent.session_id == session_id),
        )
    }
    assert f"hourly:{session_id}:clock_out_reminder" in keys
    assert f"hourly:{session_id}:clock_out_overdue" in keys


async def _employer_of(sessionmaker: Any, session_id: uuid.UUID) -> uuid.UUID:
    employer_id: uuid.UUID
    async with UnitOfWork(sessionmaker) as uow:
        hourly = await uow.session.raw.get_one(HourlySession, session_id)
        assignment = await uow.session.raw.get_one(BookingAssignment, hourly.assignment_id)
        job_row = await uow.session.raw.get_one(Job, assignment.job_id)
        employer_id = job_row.employer_id
    return employer_id


# ---------------------------------------------------------------------------
# D-11: hourly audit rows never masquerade as work days
# ---------------------------------------------------------------------------


async def test_hourly_audit_rows_use_the_hourly_entity_type(sessionmaker: Any) -> None:
    _employer, worker, _job_id, session_id = await _seed_hourly(sessionmaker)
    await _clock(sessionmaker, session_id, worker, START, START + dt.timedelta(minutes=60))
    employer = await _employer_of(sessionmaker, session_id)
    async with UnitOfWork(sessionmaker) as uow:
        await hourly_lifecycle.approve(
            uow.session,
            session_id=session_id,
            actor_id=employer,
            actor_type="employer",
            now=START + dt.timedelta(minutes=70),
            settings=_settings(),
        )
    audits = await _rows(
        sessionmaker,
        select(AuditLog).where(
            AuditLog.entity_id == session_id, AuditLog.action == "work.hourly_approved"
        ),
    )
    assert len(audits) == 1
    assert audits[0].entity_type == "hourly_session"


# ---------------------------------------------------------------------------
# D-12 / D-13 / D-14 / D-15: proposal authorization, TTL and expiry writer
# ---------------------------------------------------------------------------


async def test_proposal_ttl_comes_from_settings_and_expiry_is_durable(
    sessionmaker: Any,
) -> None:
    _employer, worker, _job_id, session_id = await _seed_hourly(sessionmaker)
    await _clock(sessionmaker, session_id, worker, START, START + dt.timedelta(minutes=60))
    employer = await _employer_of(sessionmaker, session_id)
    settings = _settings(WAGE_PROPOSAL_TTL_SECONDS=1800)
    async with UnitOfWork(sessionmaker) as uow:
        proposal = await hourly_lifecycle.propose_wage_adjustment(
            uow.session,
            session_id=session_id,
            actor_id=employer,
            kind="reduce",
            proposed_minutes=30,
            amount_paise=5_000,
            reason="Agreed half hour",
            now=START + dt.timedelta(minutes=65),
            settings=settings,
        )
    expires_at = dt.datetime.fromisoformat(proposal["expires_at"])
    assert expires_at == START + dt.timedelta(minutes=65, seconds=1800)
    timers = await _rows(
        sessionmaker,
        select(ScheduledAction).where(
            ScheduledAction.action_type == "WAGE_PROPOSAL_EXPIRE",
            ScheduledAction.entity_id == uuid.UUID(proposal["id"]),
        ),
    )
    assert len(timers) == 1
    proposal_id = uuid.UUID(proposal["id"])
    # The worker cannot answer for the employer, and an expired proposal writes
    # nothing (the durable timer owns that transition).
    async with UnitOfWork(sessionmaker) as uow:
        with pytest.raises(Forbidden):
            await hourly_lifecycle.respond_wage_proposal(
                uow.session,
                proposal_id=proposal_id,
                actor_id=employer,
                accept=False,
                now=START + dt.timedelta(minutes=70),
                settings=settings,
            )
    async with UnitOfWork(sessionmaker) as uow:
        with pytest.raises(Conflict) as raised:
            await hourly_lifecycle.respond_wage_proposal(
                uow.session,
                proposal_id=proposal_id,
                actor_id=worker,
                accept=True,
                now=START + dt.timedelta(minutes=65, seconds=1801),
                settings=settings,
            )
    assert raised.value.details["reason"] == "proposal_expired"
    stored = await _rows(sessionmaker, select(WageProposal).where(WageProposal.id == proposal_id))
    assert stored[0].status == "PENDING"  # no lost EXPIRED write, no silent accept


async def test_reduction_floor_is_typed_and_fails_closed(sessionmaker: Any) -> None:
    _employer, worker, _job_id, session_id = await _seed_hourly(sessionmaker)
    await _clock(sessionmaker, session_id, worker, START, START + dt.timedelta(minutes=60))
    employer = await _employer_of(sessionmaker, session_id)
    async with UnitOfWork(sessionmaker) as uow:
        with pytest.raises(Conflict) as raised:
            await hourly_lifecycle.propose_wage_adjustment(
                uow.session,
                session_id=session_id,
                actor_id=employer,
                kind="reduce",
                proposed_minutes=30,
                amount_paise=5_000,
                reason="Agreed half hour",
                now=START + dt.timedelta(minutes=65),
                settings=_settings(WAGE_FLOOR_PER_HOUR_PAISE=None),
            )
    assert raised.value.details["reason"] == "wage_floor_not_configured"


# ---------------------------------------------------------------------------
# O6: occurrence-specific additional-hours authorization and release
# ---------------------------------------------------------------------------


async def test_additional_hours_authorization_funds_and_releases_separately(
    sessionmaker: Any,
) -> None:
    _employer, worker, _job_id, session_id = await _seed_hourly(
        sessionmaker, payment_mode="ESCROW", fund=True
    )
    employer = await _employer_of(sessionmaker, session_id)
    async with UnitOfWork(sessionmaker) as uow:
        result = await hourly_lifecycle.authorize_additional_work(
            uow.session,
            session_id=session_id,
            actor_id=employer,
            authorized_minutes=60,
            reason="Stock count overrun",
            now=START - dt.timedelta(minutes=15),
        )
    authorization_id = uuid.UUID(result["authorization_id"])
    assert result["amount_paise"] == 10_000
    occurrence = f"topup:overage:{session_id}:{authorization_id}"
    async with UnitOfWork(sessionmaker) as uow:
        tranche = await uow.session.scalar(
            select(EscrowTranche).where(EscrowTranche.occurrence_key == occurrence)
        )
        assert tranche is not None and tranche.amount_paise == 10_000
        assert tranche.kind == "topup" and tranche.session_id == session_id
        # The lifecycle already ordered this occurrence's principal; capture it.
        order = await uow.session.scalar(
            select(FundingOrder).where(FundingOrder.tranche_id == tranche.id)
        )
        assert order is not None and order.expected_paise == 10_000
        order.status = "CAPTURED"
        order.updated_at = START
        uow.session.raw.add(
            PaymentCapture(
                funding_order_id=order.id,
                tranche_id=tranche.id,
                assignment_id=tranche.assignment_id,
                provider="mock",
                provider_payment_id=f"pay:{tranche.id}",
                actual_paise=10_000,
                currency="INR",
                captured_at=START,
                disposition="APPLIED",
            )
        )
        tranche.status = "FUNDED"
        tranche.funded_at = START
        tranche.updated_at = START
        authorization = await uow.session.raw.get_one(
            HourlyAdditionalWorkAuthorization, authorization_id
        )
        authorization.status = "FUNDED"
        authorization.updated_at = START

    # 240 contracted + 60 authorized minutes worked.
    out_at = START + dt.timedelta(minutes=300)
    await _clock(sessionmaker, session_id, worker, START, out_at)
    async with UnitOfWork(sessionmaker) as uow:
        view = await hourly_lifecycle.approve(
            uow.session,
            session_id=session_id,
            actor_id=employer,
            actor_type="employer",
            now=out_at + dt.timedelta(minutes=10),
            settings=_settings(),
        )
    assert view["approved_minutes"] == 240
    assert view["approved_additional_minutes"] == 60
    assert view["outstanding_overage_minutes"] == 0
    assert view["final_amount_paise"] == 50_000
    released = await _rows(
        sessionmaker,
        select(PaymentOperation)
        .join(EscrowTranche, EscrowTranche.id == PaymentOperation.tranche_id)
        .where(
            EscrowTranche.occurrence_key == occurrence,
            PaymentOperation.kind == "RELEASE",
        ),
    )
    assert released and released[0].requested_amount_paise == 10_000
    authorization = (
        await _rows(
            sessionmaker,
            select(HourlyAdditionalWorkAuthorization).where(
                HourlyAdditionalWorkAuthorization.id == authorization_id
            ),
        )
    )[0]
    assert authorization.status == "RELEASED"


async def test_unfunded_overage_stays_an_identified_obligation(sessionmaker: Any) -> None:
    _employer, worker, _job_id, session_id = await _seed_hourly(
        sessionmaker, payment_mode="ESCROW", fund=True
    )
    employer = await _employer_of(sessionmaker, session_id)
    out_at = START + dt.timedelta(minutes=300)
    await _clock(sessionmaker, session_id, worker, START, out_at)
    async with UnitOfWork(sessionmaker) as uow:
        view = await hourly_lifecycle.approve(
            uow.session,
            session_id=session_id,
            actor_id=employer,
            actor_type="employer",
            now=out_at + dt.timedelta(minutes=10),
            settings=_settings(),
        )
    # Codified entitlement is not truncated: 240 funded minutes are released and
    # the extra 60 minutes remain an explicit, separately identifiable obligation.
    assert view["approved_minutes"] == 240
    assert view["approved_additional_minutes"] == 0
    assert view["outstanding_overage_minutes"] == 60
    assert view["final_amount_paise"] == 40_000
    assert view["worked_minutes"] == 300
    events = await _rows(
        sessionmaker,
        select(HourlySessionEvent).where(
            HourlySessionEvent.event_key == f"hourly:{session_id}:approved"
        ),
    )
    assert events[0].evidence["outstanding_overage_minutes"] == 60


# ---------------------------------------------------------------------------
# O4A: worker corrections are reports; the authoritative clock is untouched
# ---------------------------------------------------------------------------


async def test_attendance_correction_is_appended_not_applied(sessionmaker: Any) -> None:
    _employer, worker, _job_id, session_id = await _seed_hourly(sessionmaker)
    async with UnitOfWork(sessionmaker) as uow:
        await hourly_lifecycle.clock_in(
            uow.session, session_id=session_id, actor_id=worker, now=START
        )
    async with UnitOfWork(sessionmaker) as uow:
        result = await hourly_lifecycle.report_attendance_correction(
            uow.session,
            session_id=session_id,
            actor_id=worker,
            kind="CLOCK_IN",
            reported_event_at=START - dt.timedelta(minutes=20),
            evidence={"reason_code": "attendance_correction_reported"},
            now=START + dt.timedelta(minutes=10),
        )
    assert result["status"] == "PENDING"
    row = await _session_row(sessionmaker, session_id)
    assert row.clock_in_at == START  # history preserved, never rewritten
    corrections = await _rows(
        sessionmaker,
        select(HourlyAttendanceCorrection).where(
            HourlyAttendanceCorrection.session_id == session_id
        ),
    )
    assert len(corrections) == 1
    async with UnitOfWork(sessionmaker) as uow:
        with pytest.raises(Conflict):
            await hourly_lifecycle.report_attendance_correction(
                uow.session,
                session_id=session_id,
                actor_id=worker,
                kind="CLOCK_IN",
                reported_event_at=START,
                evidence={"reason_code": "attendance_correction_reported"},
                now=START + dt.timedelta(minutes=12),
            )


# ---------------------------------------------------------------------------
# D-16 / D-16-A: a materially positive session that rounds to zero is reviewed
# ---------------------------------------------------------------------------


async def test_zero_rounded_session_goes_to_review_not_silent_payment(
    sessionmaker: Any,
) -> None:
    _employer, worker, _job_id, session_id = await _seed_hourly(sessionmaker)
    async with UnitOfWork(sessionmaker) as uow:
        await hourly_lifecycle.clock_in(
            uow.session, session_id=session_id, actor_id=worker, now=START
        )
    async with UnitOfWork(sessionmaker) as uow:
        await hourly_lifecycle.clock_out(
            uow.session,
            session_id=session_id,
            actor_id=worker,
            now=START + dt.timedelta(seconds=20),
        )
    row = await _session_row(sessionmaker, session_id)
    assert row.worked_minutes == 0 and row.response_overdue is True
    employer = await _employer_of(sessionmaker, session_id)
    async with UnitOfWork(sessionmaker) as uow:
        with pytest.raises(Conflict) as raised:
            await hourly_lifecycle.approve(
                uow.session,
                session_id=session_id,
                actor_id=employer,
                actor_type="employer",
                now=START + dt.timedelta(minutes=5),
                settings=_settings(),
            )
    assert raised.value.details["reason"] == "zero_rounded_minutes_requires_review"
    events = await _rows(
        sessionmaker,
        select(HourlySessionEvent).where(
            HourlySessionEvent.event_key == f"hourly:{session_id}:clock_out"
        ),
    )
    assert events[0].evidence["zero_rounded"] is True


# ---------------------------------------------------------------------------
# D-17: reads never take row locks
# ---------------------------------------------------------------------------


async def test_session_view_never_takes_for_update(sessionmaker: Any) -> None:
    import asyncio

    _employer, worker, _job_id, session_id = await _seed_hourly(sessionmaker)

    async def _holding_writer() -> None:
        """Hold the session row lock in one transaction (a live clock-out)."""
        async with UnitOfWork(sessionmaker) as uow:
            await lock_hourly_chain(uow.session, session_id)
            await asyncio.sleep(2.0)

    async def _reader() -> dict[str, Any]:
        await asyncio.sleep(0.2)
        view: dict[str, Any]
        async with UnitOfWork(sessionmaker) as uow:
            view = await hourly_lifecycle.hourly_session_view(
                uow.session, session_id=session_id, actor_id=worker
            )
        return view

    writer = asyncio.create_task(_holding_writer())
    try:
        view = await asyncio.wait_for(_reader(), timeout=1.5)
    finally:
        await writer
    assert view["id"] == str(session_id)
    assert view["status"] == "SCHEDULED"


# ---------------------------------------------------------------------------
# RECORD_ONLY: obligations only, never an ESCROW call (§5)
# ---------------------------------------------------------------------------


async def test_record_only_approval_creates_obligation_and_no_escrow_rows(
    sessionmaker: Any,
) -> None:
    _employer, worker, _job_id, session_id = await _seed_hourly(sessionmaker)
    await _clock(sessionmaker, session_id, worker, START, START + dt.timedelta(minutes=60))
    employer = await _employer_of(sessionmaker, session_id)
    async with UnitOfWork(sessionmaker) as uow:
        view = await hourly_lifecycle.approve(
            uow.session,
            session_id=session_id,
            actor_id=employer,
            actor_type="employer",
            now=START + dt.timedelta(minutes=70),
            settings=_settings(),
        )
    assert view["payment_state"] == "DUE"
    records = await _rows(
        sessionmaker,
        select(ExternalPaymentRecord).where(ExternalPaymentRecord.session_id == session_id),
    )
    assert len(records) == 1
    assert records[0].agreed_due_paise == 10_000 and records[0].state == "OUTSTANDING"
    assert not await _rows(
        sessionmaker,
        select(PaymentOperation).where(PaymentOperation.tranche_id.is_not(None)),
    )
    timers = {
        row.action_type
        for row in await _rows(
            sessionmaker,
            select(ScheduledAction).where(ScheduledAction.entity_id == records[0].id),
        )
    }
    assert timers == {"EXTERNAL_PAYMENT_REMINDER", "EXTERNAL_PAYMENT_ESCALATE"}


async def test_hourly_paid_only_from_confirmed_settlement(sessionmaker: Any) -> None:
    _employer, worker, _job_id, session_id = await _seed_hourly(sessionmaker)
    await _clock(sessionmaker, session_id, worker, START, START + dt.timedelta(minutes=60))
    employer = await _employer_of(sessionmaker, session_id)
    async with UnitOfWork(sessionmaker) as uow:
        await hourly_lifecycle.approve(
            uow.session,
            session_id=session_id,
            actor_id=employer,
            actor_type="employer",
            now=START + dt.timedelta(minutes=70),
            settings=_settings(),
        )
    assert (await _session_row(sessionmaker, session_id)).status == "APPROVED"
    async with UnitOfWork(sessionmaker) as uow:
        hourly = await uow.session.raw.get_one(HourlySession, session_id)
        await hourly_lifecycle.on_hourly_settled(
            uow.session, hourly, now=START + dt.timedelta(hours=2)
        )
    row = await _session_row(sessionmaker, session_id)
    assert row.status == "PAID"
    # payment_state is written by the provider/external confirmation path that
    # calls this hook; the hook itself owns only the status transition.
    assert row.payment_state == "DUE"


# ---------------------------------------------------------------------------
# D-10 / O5': activation schedules the canonical hourly timers only
# ---------------------------------------------------------------------------


async def test_activation_schedules_canonical_hourly_timers(sessionmaker: Any) -> None:
    from app.modules.work.lifecycle import schedule_activation

    _employer, _worker, _job_id, session_id = await _seed_hourly(sessionmaker)
    async with UnitOfWork(sessionmaker) as uow:
        session_row = await uow.session.raw.get_one(HourlySession, session_id)
        assignment = await uow.session.raw.get_one(BookingAssignment, session_row.assignment_id)
        await schedule_activation(
            uow.session, assignment, START - dt.timedelta(hours=3), settings=_settings()
        )
    actions = await _rows(
        sessionmaker,
        select(ScheduledAction).where(ScheduledAction.entity_id == session_id),
    )
    types = {row.action_type for row in actions}
    assert "SESSION_REMINDER" in types
    assert "HOURLY_CLOCK_OUT_OVERDUE" in types
    assert "NO_SHOW_DECLARE" in types
    # O5': the deprecated alias is never scheduled.
    assert "HOURLY_CLOCK_OUT_REMINDER" not in types


# ---------------------------------------------------------------------------
# §7: the restricted runtime role keeps append-only protections
# ---------------------------------------------------------------------------


async def test_runtime_role_cannot_mutate_append_only_hourly_ledgers(
    sessionmaker: Any, test_database_url: str
) -> None:
    """Real ``mokama_app`` credentials: SELECT/INSERT yes, UPDATE/DELETE/TRUNCATE no."""
    from sqlalchemy import text

    from tests.integration.test_honour_merge_gate import _runtime_engine

    _employer, worker, _job_id, session_id = await _seed_hourly(sessionmaker)
    async with UnitOfWork(sessionmaker) as uow:
        await hourly_lifecycle.clock_in(
            uow.session, session_id=session_id, actor_id=worker, now=START
        )
    owner, runtime, password = await _runtime_engine(test_database_url)
    from sqlalchemy.ext.asyncio import async_sessionmaker

    runtime_sessions = async_sessionmaker(runtime, expire_on_commit=False, autoflush=False)
    try:
        async with UnitOfWork(runtime_sessions) as uow:
            assert await uow.session.scalar(text("SELECT current_user")) == "mokama_app"
            # INSERT + SELECT are the application's legitimate append path.
            await uow.session.execute(
                text(
                    "INSERT INTO hourly_session_events "
                    "(id, session_id, assignment_id, event_key, after_status, actor_type, "
                    " created_at, evidence) "
                    "SELECT gen_random_uuid(), id, assignment_id, 'runtime:probe', "
                    "       'CLOCKED_IN', 'system', now(), '{\"probe\": true}'::jsonb "
                    "FROM hourly_sessions WHERE id = :sid"
                ),
                {"sid": session_id},
            )
            assert (
                await uow.session.scalar(
                    text(
                        "SELECT count(*) FROM hourly_session_events "
                        "WHERE event_key = 'runtime:probe'"
                    )
                )
                == 1
            )
        probes: list[tuple[str, dict[str, Any]]] = [
            (
                "UPDATE hourly_session_events SET reason = 'tamper' "
                "WHERE event_key = 'runtime:probe'",
                {},
            ),
            ("DELETE FROM hourly_session_events WHERE event_key = 'runtime:probe'", {}),
            ("TRUNCATE TABLE hourly_session_events", {}),
            ("UPDATE audit_log SET action = 'tamper'", {}),
            ("DELETE FROM audit_log", {}),
            ("TRUNCATE TABLE audit_log", {}),
        ]
        for statement, params in probes:
            async with UnitOfWork(runtime_sessions) as uow:
                with pytest.raises(Exception) as raised:
                    await uow.session.execute(text(statement), params)
                message = str(raised.value).lower()
                assert "permission denied" in message or "insufficient_privilege" in message, (
                    f"{statement} was not refused: {raised.value}"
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


async def test_execution_paths_run_as_the_restricted_runtime_role(
    sessionmaker: Any, test_database_url: str
) -> None:
    """The whole hourly path executes with the least-privilege runtime role."""
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from tests.integration.test_honour_merge_gate import _runtime_engine

    _employer, worker, _job_id, session_id = await _seed_hourly(sessionmaker)
    employer = await _employer_of(sessionmaker, session_id)
    owner, runtime, _password = await _runtime_engine(test_database_url)
    runtime_sessions = async_sessionmaker(runtime, expire_on_commit=False, autoflush=False)
    try:
        async with UnitOfWork(runtime_sessions) as uow:
            assert await uow.session.scalar(text("SELECT current_user")) == "mokama_app"
            await hourly_lifecycle.clock_in(
                uow.session, session_id=session_id, actor_id=worker, now=START
            )
        async with UnitOfWork(runtime_sessions) as uow:
            await hourly_lifecycle.clock_out(
                uow.session,
                session_id=session_id,
                actor_id=worker,
                now=START + dt.timedelta(minutes=90),
            )
        async with UnitOfWork(runtime_sessions) as uow:
            view = await hourly_lifecycle.approve(
                uow.session,
                session_id=session_id,
                actor_id=employer,
                actor_type="employer",
                now=START + dt.timedelta(minutes=100),
                settings=_settings(),
            )
        assert view["status"] == "APPROVED" and view["final_amount_paise"] == 15_000
        async with UnitOfWork(runtime_sessions) as uow:
            assert await uow.session.scalar(text("SELECT current_user")) == "mokama_app"
            assert (
                await uow.session.scalar(
                    text("SELECT count(*) FROM hourly_session_events WHERE session_id = :sid"),
                    {"sid": session_id},
                )
                >= 3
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


# ---------------------------------------------------------------------------
# Prompt 16 item 6: the hourly approval window is timer-driven
# ---------------------------------------------------------------------------


async def test_clock_out_arms_approval_timers_and_auto_approve_pays_once(
    sessionmaker: Any,
) -> None:
    _employer, worker, _job_id, session_id = await _seed_hourly(sessionmaker)
    out_at = START + dt.timedelta(minutes=60)
    await _clock(sessionmaker, session_id, worker, START, out_at)
    actions = await _rows(
        sessionmaker,
        select(ScheduledAction).where(ScheduledAction.entity_id == session_id),
    )
    types = {row.action_type for row in actions}
    assert {"APPROVAL_REMINDER_12H", "APPROVAL_REMINDER_22H", "AUTO_APPROVE"} <= types
    auto = next(row for row in actions if row.action_type == "AUTO_APPROVE")
    assert auto.run_at == out_at + dt.timedelta(seconds=86_400)

    # Drive the real handler through a real claim once the window has elapsed.
    from app.core.clock import FrozenClock
    from app.modules.scheduler import repository as scheduler_repository
    from app.modules.scheduler.contracts import Claim, HandlerContext
    from app.modules.scheduler.handlers import production_registry

    clock: Any = FrozenClock()
    clock.set(out_at + dt.timedelta(seconds=86_401))
    async with UnitOfWork(sessionmaker) as uow:
        due = await scheduler_repository.claim_due(
            uow.session,
            now=clock.now(),
            limit=50,
            max_attempts=5,
            lease_seconds=60,
        )
    target = next(row for row in due if row.action_type == "AUTO_APPROVE")
    claim = Claim(
        action_id=target.id,
        action_type=target.action_type,
        entity_type=target.entity_type,
        entity_id=target.entity_id,
        logical_key=target.logical_key,
        payload=dict(target.payload or {}),
        lease_token=target.lease_token,
        fencing_token=target.fencing_token,
        attempts=target.attempts,
        original_run_at=target.original_run_at,
    )
    async with UnitOfWork(sessionmaker) as uow:
        handler = production_registry().get("AUTO_APPROVE")
        assert handler is not None
        ctx = HandlerContext(session=uow.session, claim=claim, clock=clock, settings=_settings())
        result = await handler.run(ctx)  # type: ignore[arg-type]
        fenced = ctx.fenced_row
        assert fenced is not None
        await scheduler.complete_locked(fenced, result=result, now=clock.now())
    assert result.result == {"status": "AUTO_APPROVED"}
    row = await _session_row(sessionmaker, session_id)
    assert row.status == "AUTO_APPROVED"
    assert row.approved_minutes == 60
    assert row.final_amount_paise == 10_000
    assert row.computed_amount_paise == BASE_AMOUNT  # anchor still immutable


async def test_escrow_fully_reduced_session_closes_zero_due(sessionmaker: Any) -> None:
    """A fully reduced ESCROW session refunds the principal and closes PAID."""
    _employer, worker, _job_id, session_id = await _seed_hourly(
        sessionmaker, payment_mode="ESCROW", fund=True
    )
    employer = await _employer_of(sessionmaker, session_id)
    await _clock(sessionmaker, session_id, worker, START, START + dt.timedelta(minutes=60))
    async with UnitOfWork(sessionmaker) as uow:
        proposal = await hourly_lifecycle.propose_wage_adjustment(
            uow.session,
            session_id=session_id,
            actor_id=employer,
            kind="reduce",
            proposed_minutes=0,
            amount_paise=10_000,
            reason="Session cancelled by mutual agreement after clock-out",
            now=START + dt.timedelta(minutes=65),
            settings=_settings(),
        )
        proposal_id = uuid.UUID(proposal["id"])
    async with UnitOfWork(sessionmaker) as uow:
        await hourly_lifecycle.respond_wage_proposal(
            uow.session,
            proposal_id=proposal_id,
            actor_id=worker,
            accept=True,
            now=START + dt.timedelta(minutes=70),
            settings=_settings(),
        )
    async with UnitOfWork(sessionmaker) as uow:
        view = await hourly_lifecycle.approve(
            uow.session,
            session_id=session_id,
            actor_id=employer,
            actor_type="employer",
            now=START + dt.timedelta(minutes=75),
            settings=_settings(),
        )
    assert view["approved_minutes"] == 0
    assert view["final_amount_paise"] == 0
    row = await _session_row(sessionmaker, session_id)
    assert (row.status, row.payment_state) == ("PAID", "SETTLED")
    async with UnitOfWork(sessionmaker) as uow:
        tranche = await uow.session.scalar(
            select(EscrowTranche).where(
                EscrowTranche.session_id == session_id, EscrowTranche.kind == "hourly"
            )
        )
        assert tranche is not None
        refunds = (
            (
                await uow.session.execute(
                    select(PaymentOperation).where(
                        PaymentOperation.tranche_id == tranche.id,
                        PaymentOperation.kind == "REFUND",
                    )
                )
            )
            .scalars()
            .all()
        )
        assert refunds and refunds[0].requested_amount_paise == BASE_AMOUNT
