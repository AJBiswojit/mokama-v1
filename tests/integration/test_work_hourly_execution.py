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
from typing import Any, cast

import pytest
from app.core.errors import Conflict, Forbidden
from app.core.uow import UnitOfWork
from app.db.models.disputes import Dispute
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


async def test_session_view_never_takes_for_update(db_engine: Any, sessionmaker: Any) -> None:
    """A party read completes while a live transaction holds the session row lock.

    Ordering is driven by events, not wall-clock windows: the writer signals once it
    holds ``FOR UPDATE``, the reader must finish before the writer is released, and
    every statement the reader issues is captured and checked for a lock clause. A
    reader that waited on the row would never finish, so the bounded wait below
    fails the test instead of letting it pass.
    """
    import asyncio

    from sqlalchemy import event

    _employer, worker, _job_id, session_id = await _seed_hourly(sessionmaker)
    writer_holds = asyncio.Event()
    reader_done = asyncio.Event()
    capturing = False
    statements: list[str] = []

    def _capture(conn: Any, cursor: Any, statement: str, *_args: Any) -> None:
        if capturing:
            statements.append(statement)

    event.listen(db_engine.sync_engine, "before_cursor_execute", _capture)

    async def _holding_writer() -> None:
        """Hold the session row lock in one transaction (a live clock-out)."""
        async with UnitOfWork(sessionmaker) as uow:
            await lock_hourly_chain(uow.session, session_id)
            writer_holds.set()
            await asyncio.wait_for(reader_done.wait(), timeout=30)

    async def _reader() -> dict[str, Any]:
        nonlocal capturing
        await asyncio.wait_for(writer_holds.wait(), timeout=30)
        capturing = True
        try:
            async with UnitOfWork(sessionmaker) as uow:
                view = await hourly_lifecycle.hourly_session_view(
                    uow.session, session_id=session_id, actor_id=worker
                )
        finally:
            capturing = False
            reader_done.set()
        return view

    writer = asyncio.create_task(_holding_writer())
    try:
        view = await asyncio.wait_for(_reader(), timeout=30)
    finally:
        reader_done.set()
        await writer
        event.remove(db_engine.sync_engine, "before_cursor_execute", _capture)
    assert view["id"] == str(session_id)
    assert view["status"] == "SCHEDULED"
    assert statements, "the reader issued no statements to inspect"
    lock_clauses = [
        s
        for s in statements
        if "FOR UPDATE" in s.upper()
        or "FOR SHARE" in s.upper()
        or "FOR NO KEY UPDATE" in s.upper()
        or "FOR KEY SHARE" in s.upper()
    ]
    assert lock_clauses == [], lock_clauses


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
    """A consented full waiver with no configured floor closes PAID once.

    Part M M5 forbids paying less than the applicable wage for time actually
    worked, so this outcome is reachable only when the deployment configures no
    statutory hourly minimum (floor 0) and the worker explicitly accepts. The
    protected case is covered by
    ``test_reduction_below_earned_floor_is_refused``.
    """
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
            settings=_settings(WAGE_FLOOR_PER_HOUR_PAISE=0),
        )
        proposal_id = uuid.UUID(proposal["id"])
    async with UnitOfWork(sessionmaker) as uow:
        await hourly_lifecycle.respond_wage_proposal(
            uow.session,
            proposal_id=proposal_id,
            actor_id=worker,
            accept=True,
            now=START + dt.timedelta(minutes=70),
            settings=_settings(WAGE_FLOOR_PER_HOUR_PAISE=0),
        )
    async with UnitOfWork(sessionmaker) as uow:
        view = await hourly_lifecycle.approve(
            uow.session,
            session_id=session_id,
            actor_id=employer,
            actor_type="employer",
            now=START + dt.timedelta(minutes=75),
            settings=_settings(WAGE_FLOOR_PER_HOUR_PAISE=0),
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


# ---------------------------------------------------------------------------
# Acceptance gate §1: the wage floor protects time actually worked
# ---------------------------------------------------------------------------


async def _clocked_out(
    sessionmaker: Any, *, payment_mode: str = "RECORD_ONLY"
) -> tuple[Any, Any, Any, Any]:
    employer, worker, job_id, session_id = await _seed_hourly(
        sessionmaker, payment_mode=payment_mode, fund=payment_mode == "ESCROW"
    )
    await _clock(sessionmaker, session_id, worker, START, START + dt.timedelta(minutes=60))
    return employer, worker, job_id, session_id


async def test_reduction_below_earned_floor_is_refused(sessionmaker: Any) -> None:
    """A 60-minute session cannot be reduced to zero or to a token amount.

    The floor is evaluated against the protected worked time, so consent alone
    can never convert performed work into a full or token forfeiture.
    """
    employer, _worker, _job_id, session_id = await _clocked_out(sessionmaker)
    now = START + dt.timedelta(minutes=65)
    # Floor 5 000/h over 60 worked minutes protects 5 000 paise.
    for proposed_minutes, amount_paise in ((0, 10_000), (1, 9_833)):
        async with UnitOfWork(sessionmaker) as uow:
            with pytest.raises(Conflict) as raised:
                await hourly_lifecycle.propose_wage_adjustment(
                    uow.session,
                    session_id=session_id,
                    actor_id=employer,
                    kind="reduce",
                    proposed_minutes=proposed_minutes,
                    amount_paise=amount_paise,
                    reason="Employer asks for a full waiver",
                    now=now,
                    settings=_settings(),
                )
        assert raised.value.details["reason"] == "reduction_below_earned_floor"
        assert raised.value.details["protected_worked_minutes"] == 60
        assert raised.value.details["earned_floor_paise"] == 5_000
    stored = await _rows(
        sessionmaker, select(WageProposal).where(WageProposal.session_id == session_id)
    )
    assert stored == []

    # A reduction that stays at/above the floor wage is still allowed.
    async with UnitOfWork(sessionmaker) as uow:
        allowed = await hourly_lifecycle.propose_wage_adjustment(
            uow.session,
            session_id=session_id,
            actor_id=employer,
            kind="reduce",
            proposed_minutes=30,
            amount_paise=5_000,
            reason="Agreed half hour",
            now=now,
            settings=_settings(),
        )
    assert allowed["proposed_minutes"] == 30


async def test_missing_floor_blocks_reductions_but_not_full_wage(sessionmaker: Any) -> None:
    """Fail closed for reductions only; a full-wage approval never needs a floor."""
    employer, _worker, _job_id, session_id = await _clocked_out(sessionmaker)
    now = START + dt.timedelta(minutes=65)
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
                now=now,
                settings=_settings(WAGE_FLOOR_PER_HOUR_PAISE=None),
            )
    assert raised.value.details["reason"] == "wage_floor_not_configured"

    # No reduction proposal and no floor: the employer still pays the full wage.
    async with UnitOfWork(sessionmaker) as uow:
        view = await hourly_lifecycle.approve(
            uow.session,
            session_id=session_id,
            actor_id=employer,
            actor_type="employer",
            now=now,
            settings=_settings(WAGE_FLOOR_PER_HOUR_PAISE=None),
        )
    assert view["approved_minutes"] == 60
    assert view["final_amount_paise"] == 10_000


async def test_approved_work_completes_the_job_with_paid_work_honour(sessionmaker: Any) -> None:
    """Prompt 16 item 7: a PAID hourly session completes the job exactly once."""
    employer, worker, job_id, session_id = await _clocked_out(sessionmaker)
    now = START + dt.timedelta(minutes=65)
    async with UnitOfWork(sessionmaker) as uow:
        await hourly_lifecycle.approve(
            uow.session,
            session_id=session_id,
            actor_id=employer,
            actor_type="employer",
            now=now,
            settings=_settings(),
        )
    # Approval alone never completes the job: the obligation is still open.
    async with UnitOfWork(sessionmaker) as uow:
        job = await uow.session.raw.get_one(Job, job_id)
    assert job.status in {"BOOKED", "IN_PROGRESS"}

    async with UnitOfWork(sessionmaker) as uow:
        hourly = await uow.session.raw.get_one(HourlySession, session_id)
        # The receipt path records the confirmed settlement on the unit before
        # firing the PAID hook (payments/service.py contract).
        hourly.payment_state = "SETTLED"
        hourly.updated_at = now + dt.timedelta(hours=1)
        await hourly_lifecycle.on_hourly_external_settled(
            uow.session,
            await uow.session.raw.get_one(BookingAssignment, hourly.assignment_id),
            hourly,
            now=now + dt.timedelta(hours=1),
            settings=_settings(),
        )
    async with UnitOfWork(sessionmaker) as uow:
        job = await uow.session.raw.get_one(Job, job_id)
        assignment = await uow.session.raw.get_one(BookingAssignment, hourly.assignment_id)
    assert job.status == "COMPLETED" and assignment.status == "completed"
    async with UnitOfWork(sessionmaker) as uow:
        events = (
            (
                await uow.session.execute(
                    select(HonourEvent).where(
                        HonourEvent.event_type.in_(("completed_work", "employer_silent_review")),
                        HonourEvent.user_id.in_((worker, employer)),
                    )
                )
            )
            .scalars()
            .all()
        )
    completed = [row for row in events if row.event_type == "completed_work"]
    assert {row.user_id for row in completed} == {worker, employer}
    assert len(completed) == 2  # once per assignment, both roles

    # A second settlement notification must not duplicate the reward.
    async with UnitOfWork(sessionmaker) as uow:
        hourly = await uow.session.raw.get_one(HourlySession, session_id)
        await hourly_lifecycle.on_hourly_external_settled(
            uow.session,
            assignment,
            hourly,
            now=now + dt.timedelta(hours=2),
            settings=_settings(),
        )
    async with UnitOfWork(sessionmaker) as uow:
        again = (
            (
                await uow.session.execute(
                    select(HonourEvent).where(HonourEvent.event_type == "completed_work")
                )
            )
            .scalars()
            .all()
        )
    assert len(again) == 2


async def test_zero_due_closure_mints_no_completed_work_reward(sessionmaker: Any) -> None:
    """A zero-earning PAID session must not award paid-work Honour."""
    employer, worker, job_id, session_id = await _seed_hourly(
        sessionmaker, payment_mode="ESCROW", fund=True
    )
    await _clock(sessionmaker, session_id, worker, START, START + dt.timedelta(minutes=60))
    async with UnitOfWork(sessionmaker) as uow:
        proposal = await hourly_lifecycle.propose_wage_adjustment(
            uow.session,
            session_id=session_id,
            actor_id=employer,
            kind="reduce",
            proposed_minutes=0,
            amount_paise=10_000,
            reason="Waiver agreed with no configured statutory floor",
            now=START + dt.timedelta(minutes=65),
            settings=_settings(WAGE_FLOOR_PER_HOUR_PAISE=0),
        )
        proposal_id = uuid.UUID(proposal["id"])
    async with UnitOfWork(sessionmaker) as uow:
        await hourly_lifecycle.respond_wage_proposal(
            uow.session,
            proposal_id=proposal_id,
            actor_id=worker,
            accept=True,
            now=START + dt.timedelta(minutes=70),
            settings=_settings(WAGE_FLOOR_PER_HOUR_PAISE=0),
        )
    async with UnitOfWork(sessionmaker) as uow:
        await hourly_lifecycle.approve(
            uow.session,
            session_id=session_id,
            actor_id=employer,
            actor_type="employer",
            now=START + dt.timedelta(minutes=75),
            settings=_settings(WAGE_FLOOR_PER_HOUR_PAISE=0),
        )
    async with UnitOfWork(sessionmaker) as uow:
        job = await uow.session.raw.get_one(Job, job_id)
        honour_rows = (
            (await uow.session.execute(select(HonourEvent).where(HonourEvent.user_id == worker)))
            .scalars()
            .all()
        )
        captures = (
            (
                await uow.session.execute(
                    select(PaymentOperation).where(PaymentOperation.kind == "RELEASE")
                )
            )
            .scalars()
            .all()
        )
    assert job.status == "COMPLETED"
    assert [row.event_type for row in honour_rows if row.event_type == "completed_work"] == []
    assert captures == []  # no provider settlement was fabricated


# ---------------------------------------------------------------------------
# Acceptance gate §3: effective privileges and ledger immutability
# ---------------------------------------------------------------------------

_MUTABLE_COLUMNS: dict[str, set[str]] = {
    "hourly_additional_work_authorizations": {"status", "tranche_id", "updated_at"},
    "hourly_attendance_corrections": {"status", "resolved_at", "updated_at"},
}


async def _sqlstate(session: Any, statement: str, params: dict[str, Any] | None = None) -> str:
    from sqlalchemy.exc import DBAPIError

    with pytest.raises(DBAPIError) as raised:
        await session.execute(text_statement(statement), params or {})
    orig = raised.value.orig
    return str(getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None))


def text_statement(statement: str) -> Any:
    from sqlalchemy import text

    return text(statement)


async def test_runtime_role_privilege_matrix_and_ledger_immutability(
    sessionmaker: Any, test_database_url: str
) -> None:
    """Effective grants, permitted transitions and denied rewrites (§3).

    Append-only evidence (``hourly_session_events``, ``audit_log``) is
    SELECT/INSERT only. The two lifecycle ledgers allow in-place *status*
    transitions but no rewrite of an agreed term or of reported evidence, and
    never a DELETE. Protection is privilege-based: no immutability triggers
    exist on these tables.
    """
    from tests.integration.test_honour_merge_gate import _runtime_engine

    employer, worker, _job_id, session_id = await _clocked_out(sessionmaker, payment_mode="ESCROW")
    now = START + dt.timedelta(minutes=65)
    async with UnitOfWork(sessionmaker) as uow:
        authorization = await hourly_lifecycle.authorize_additional_work(
            uow.session,
            session_id=session_id,
            actor_id=employer,
            authorized_minutes=30,
            reason="Agreed extra half hour of stock work",
            now=now,
        )
        authorization_id = uuid.UUID(authorization["authorization_id"])
        correction = await hourly_lifecycle.report_attendance_correction(
            uow.session,
            session_id=session_id,
            actor_id=worker,
            kind="CLOCK_IN",
            reported_event_at=START,
            evidence={"recorded_seconds": 0, "reason_code": "worker_report_clock_in"},
            now=now,
        )
        correction_id = uuid.UUID(correction["id"])
    owner, runtime, password = await _runtime_engine(test_database_url)
    from sqlalchemy.ext.asyncio import async_sessionmaker

    runtime_sessions = async_sessionmaker(runtime, expire_on_commit=False, autoflush=False)
    tables = (
        "hourly_session_events",
        "hourly_additional_work_authorizations",
        "hourly_attendance_corrections",
        "audit_log",
    )
    try:
        async with UnitOfWork(runtime_sessions) as uow:
            session_var = uow.session
            assert await session_var.scalar(text_statement("SELECT current_user")) == "mokama_app"
            assert await session_var.scalar(text_statement("SELECT session_user")) == "mokama_app"

            table_grants = {
                (str(row[0]), str(row[1]))
                for row in (
                    await session_var.execute(
                        text_statement(
                            "SELECT table_name, privilege_type "
                            "FROM information_schema.role_table_grants "
                            "WHERE grantee = 'mokama_app' AND table_schema = 'public' "
                            "AND table_name = ANY(CAST(:tables AS text[]))"
                        ),
                        {"tables": list(tables)},
                    )
                ).all()
            }
            assert table_grants == {
                (table, privilege) for table in tables for privilege in ("SELECT", "INSERT")
            }, sorted(table_grants)

            column_updates = {
                (str(row[0]), str(row[1]))
                for row in (
                    await session_var.execute(
                        text_statement(
                            "SELECT table_name, column_name "
                            "FROM information_schema.column_privileges "
                            "WHERE grantee = 'mokama_app' AND privilege_type = 'UPDATE' "
                            "AND table_schema = 'public' "
                            "AND table_name = ANY(CAST(:tables AS text[]))"
                        ),
                        {"tables": list(_MUTABLE_COLUMNS)},
                    )
                ).all()
            }
            assert column_updates == {
                (table, column) for table, columns in _MUTABLE_COLUMNS.items() for column in columns
            }, sorted(column_updates)
            assert not {
                (str(row[0]), str(row[1]))
                for row in (
                    await session_var.execute(
                        text_statement(
                            "SELECT table_name, privilege_type "
                            "FROM information_schema.role_table_grants "
                            "WHERE grantee = 'mokama_app' AND privilege_type IN "
                            "('UPDATE', 'DELETE', 'TRUNCATE') AND table_schema = 'public' "
                            "AND table_name = ANY(CAST(:tables AS text[]))"
                        ),
                        {"tables": list(tables)},
                    )
                ).all()
            }

            triggers = {
                str(row[0]): int(row[1])
                for row in (
                    await session_var.execute(
                        text_statement(
                            "SELECT c.relname, count(t.oid) FROM pg_class c "
                            "LEFT JOIN pg_trigger t ON t.tgrelid = c.oid AND NOT t.tgisinternal "
                            "WHERE c.relname = ANY(CAST(:tables AS text[])) GROUP BY c.relname"
                        ),
                        {"tables": list(tables)},
                    )
                ).all()
            }
            assert triggers == dict.fromkeys(tables, 0), triggers

            # Permitted in-place lifecycle transitions.
            await session_var.execute(
                text_statement(
                    "UPDATE hourly_additional_work_authorizations "
                    "SET status = 'CANCELLED', updated_at = now() WHERE id = :id"
                ),
                {"id": authorization_id},
            )
            await session_var.execute(
                text_statement(
                    "UPDATE hourly_attendance_corrections "
                    "SET status = 'ACCEPTED', resolved_at = now(), updated_at = now() "
                    "WHERE id = :id"
                ),
                {"id": correction_id},
            )
            assert (
                await session_var.scalar(
                    text_statement("SELECT count(*) FROM hourly_session_events"), {}
                )
                > 0
            )
        # ...but never a rewrite of the terms, the evidence or history.
        denials: tuple[tuple[str, dict[str, Any]], ...] = (
            (
                "UPDATE hourly_additional_work_authorizations SET authorized_minutes = 999 "
                "WHERE id = :id",
                {"id": authorization_id},
            ),
            (
                "UPDATE hourly_additional_work_authorizations SET rate_per_hour_paise = 1 "
                "WHERE id = :id",
                {"id": authorization_id},
            ),
            (
                "UPDATE hourly_additional_work_authorizations SET reason = 'rewritten' "
                "WHERE id = :id",
                {"id": authorization_id},
            ),
            (
                "UPDATE hourly_attendance_corrections "
                "SET evidence = '{\"forged\": true}'::jsonb WHERE id = :id",
                {"id": correction_id},
            ),
            (
                "UPDATE hourly_attendance_corrections SET reported_event_at = now() WHERE id = :id",
                {"id": correction_id},
            ),
            ("DELETE FROM hourly_additional_work_authorizations", {}),
            ("DELETE FROM hourly_attendance_corrections", {}),
            ("TRUNCATE TABLE hourly_additional_work_authorizations", {}),
            ("TRUNCATE TABLE hourly_attendance_corrections", {}),
            ("UPDATE hourly_session_events SET reason = 'tamper'", {}),
            ("DELETE FROM hourly_session_events", {}),
            ("TRUNCATE TABLE hourly_session_events", {}),
            ("UPDATE audit_log SET action = 'tamper'", {}),
            ("DELETE FROM audit_log", {}),
            ("TRUNCATE TABLE audit_log", {}),
        )
        for statement, params in denials:
            async with UnitOfWork(runtime_sessions) as probe:
                assert await _sqlstate(probe.session, statement, params) == "42501", statement
    finally:
        async with owner.begin() as connection:
            command = await connection.scalar(
                text_statement(
                    "SELECT format('ALTER ROLE mokama_app PASSWORD %L', CAST(:password AS text))"
                ),
                {"password": None},
            )
            await connection.execute(text_statement(str(command)))
            await connection.execute(
                text_statement(
                    "SELECT set_config('mokama.test.runtime_password', "
                    "CAST(:password AS text), false)"
                ),
                {"password": password},
            )
        await runtime.dispose()
        await owner.dispose()

    # The app role keeps working after the probes (mutable transition committed).
    async with UnitOfWork(sessionmaker) as uow:
        row = await uow.session.raw.get_one(HourlyAdditionalWorkAuthorization, authorization_id)
        assert row.status == "CANCELLED"


# ---------------------------------------------------------------------------
# Acceptance gate §4: ordinary hourly cancellation protects earned wages
# ---------------------------------------------------------------------------


async def _cancel_job(
    sessionmaker: Any,
    job_id: uuid.UUID,
    employer: uuid.UUID,
    now: dt.datetime,
    *,
    worker: bool = False,
) -> dict[str, Any]:
    from app.modules.payments.cancellation import cancel_with_settlement

    result: dict[str, Any]
    async with UnitOfWork(sessionmaker) as uow:
        result = await cancel_with_settlement(
            uow.session,
            job_id=job_id,
            actor=employer,
            worker_cancel=worker,
            reason="Employer cancelled the hourly shift",
            now=now,
            settings=_settings(),
        )
    return result


async def _tranche_ops(sessionmaker: Any, session_id: uuid.UUID) -> list[Any]:
    rows: list[Any] = []
    async with UnitOfWork(sessionmaker) as uow:
        tranche_ids = (
            (
                await uow.session.execute(
                    select(EscrowTranche.id).where(EscrowTranche.session_id == session_id)
                )
            )
            .scalars()
            .all()
        )
        if tranche_ids:
            rows = list(
                (
                    await uow.session.execute(
                        select(PaymentOperation)
                        .where(PaymentOperation.tranche_id.in_(tranche_ids))
                        .order_by(PaymentOperation.created_at)
                    )
                )
                .scalars()
                .all()
            )
    return rows


async def test_cancellation_before_clock_in_refunds_the_hourly_principal(
    sessionmaker: Any,
) -> None:
    employer, _worker, job_id, session_id = await _seed_hourly(
        sessionmaker, payment_mode="ESCROW", fund=True
    )
    # Outside the 12h free window: a pure no-work cancellation, full refund.
    result = await _cancel_job(sessionmaker, job_id, employer, START - dt.timedelta(hours=24))
    row = await _session_row(sessionmaker, session_id)
    assert row.status == "CANCELLED"
    assert row.computed_amount_paise == BASE_AMOUNT  # anchor untouched
    ops = await _tranche_ops(sessionmaker, session_id)
    assert [(op.kind, op.requested_amount_paise) for op in ops] == [("REFUND", BASE_AMOUNT)]
    assert result["held_for_work_in_progress"] == []


async def test_cancellation_during_work_holds_the_principal_for_the_earned_wage(
    sessionmaker: Any,
) -> None:
    employer, worker, job_id, session_id = await _seed_hourly(
        sessionmaker, payment_mode="ESCROW", fund=True
    )
    async with UnitOfWork(sessionmaker) as uow:
        await hourly_lifecycle.clock_in(
            uow.session, session_id=session_id, actor_id=worker, now=START
        )
        await hourly_lifecycle.confirm_clock_in(
            uow.session,
            session_id=session_id,
            actor_id=employer,
            actor_type="employer",
            now=START,
        )
    # Work is in progress: the principal is held, not refunded or replaced by a
    # percentage of the funding cap.
    result = await _cancel_job(sessionmaker, job_id, employer, START + dt.timedelta(minutes=40))
    row = await _session_row(sessionmaker, session_id)
    assert row.status == "CLOCKED_IN"  # attendance evidence preserved
    assert row.clock_out_at is None  # no end time invented
    assert await _tranche_ops(sessionmaker, session_id) == []
    assert len(result["held_for_work_in_progress"]) == 1

    # The worker can still finish: earned minutes pay from the held principal
    # and the remainder returns to the employer (ROUND_HALF_UP throughout).
    async with UnitOfWork(sessionmaker) as uow:
        await hourly_lifecycle.clock_out(
            uow.session,
            session_id=session_id,
            actor_id=worker,
            now=START + dt.timedelta(minutes=90),
            settings=_settings(),
        )
    async with UnitOfWork(sessionmaker) as uow:
        view = await hourly_lifecycle.approve(
            uow.session,
            session_id=session_id,
            actor_id=employer,
            actor_type="employer",
            now=START + dt.timedelta(minutes=95),
            settings=_settings(),
        )
    assert view["approved_minutes"] == 90
    assert view["final_amount_paise"] == 15_000  # earned wage is unchanged
    # D-16-O: cancelled after employer-confirmed arrival, so the protected base is
    # max(earned 15 000, 50 % guarantee 20 000) = 20 000; the rest is refunded.
    ops = await _tranche_ops(sessionmaker, session_id)
    assert sorted((op.kind, op.requested_amount_paise) for op in ops) == [
        ("REFUND", 20_000),
        ("RELEASE", 20_000),
    ]
    row = await _session_row(sessionmaker, session_id)
    assert row.computed_amount_paise == BASE_AMOUNT


async def test_cancellation_after_clock_out_pays_the_earned_minutes(
    sessionmaker: Any,
) -> None:
    employer, worker, job_id, session_id = await _seed_hourly(
        sessionmaker, payment_mode="ESCROW", fund=True
    )
    await _clock(sessionmaker, session_id, worker, START, START + dt.timedelta(minutes=61))
    result = await _cancel_job(sessionmaker, job_id, employer, START + dt.timedelta(minutes=70))
    assert result["held_for_work_in_progress"] == []
    row = await _session_row(sessionmaker, session_id)
    assert row.status == "CLOCKED_OUT"  # history preserved, not CANCELLED
    ops = await _tranche_ops(sessionmaker, session_id)
    # 61 minutes at 10 000/h is 10 167 paise (ROUND_HALF_UP), identical to the
    # amount approval would compute.
    assert sorted((op.kind, op.requested_amount_paise) for op in ops) == [
        ("REFUND", BASE_AMOUNT - 10_167),
        ("RELEASE", 10_167),
    ]


async def test_cancellation_after_approval_keeps_the_obligation(
    sessionmaker: Any,
) -> None:
    employer, worker, job_id, session_id = await _seed_hourly(
        sessionmaker, payment_mode="ESCROW", fund=True
    )
    await _clock(sessionmaker, session_id, worker, START, START + dt.timedelta(minutes=60))
    async with UnitOfWork(sessionmaker) as uow:
        await hourly_lifecycle.approve(
            uow.session,
            session_id=session_id,
            actor_id=employer,
            actor_type="employer",
            now=START + dt.timedelta(minutes=65),
            settings=_settings(),
        )
    before = await _tranche_ops(sessionmaker, session_id)
    # Approval itself released the earned wage and refunded the remainder.
    assert sorted((op.kind, op.requested_amount_paise) for op in before) == [
        ("REFUND", BASE_AMOUNT - 10_000),
        ("RELEASE", 10_000),
    ]
    await _cancel_job(sessionmaker, job_id, employer, START + dt.timedelta(minutes=70))
    row = await _session_row(sessionmaker, session_id)
    assert row.status == "APPROVED"  # payout remains pending, never erased
    assert row.final_amount_paise == 10_000
    after = await _tranche_ops(sessionmaker, session_id)
    assert [op.id for op in after] == [op.id for op in before]


async def test_worker_cancellation_never_erases_earned_hourly_wages(
    sessionmaker: Any,
) -> None:
    _employer, worker, job_id, session_id = await _seed_hourly(
        sessionmaker, payment_mode="ESCROW", fund=True
    )
    await _clock(sessionmaker, session_id, worker, START, START + dt.timedelta(minutes=45))
    await _cancel_job(sessionmaker, job_id, worker, START + dt.timedelta(minutes=50), worker=True)
    row = await _session_row(sessionmaker, session_id)
    assert row.status == "CLOCKED_OUT"
    ops = await _tranche_ops(sessionmaker, session_id)
    assert sorted((op.kind, op.requested_amount_paise) for op in ops) == [
        ("REFUND", BASE_AMOUNT - 7_500),
        ("RELEASE", 7_500),
    ]


async def test_cancellation_holds_authorized_additional_hours_while_clocked_in(
    sessionmaker: Any,
) -> None:
    employer, worker, job_id, session_id = await _seed_hourly(
        sessionmaker, payment_mode="ESCROW", fund=True
    )
    async with UnitOfWork(sessionmaker) as uow:
        await hourly_lifecycle.clock_in(
            uow.session, session_id=session_id, actor_id=worker, now=START
        )
        await hourly_lifecycle.confirm_clock_in(
            uow.session,
            session_id=session_id,
            actor_id=employer,
            actor_type="employer",
            now=START,
        )
        authorization = await hourly_lifecycle.authorize_additional_work(
            uow.session,
            session_id=session_id,
            actor_id=employer,
            authorized_minutes=30,
            reason="Extra stock counting agreed on site",
            now=START + dt.timedelta(minutes=10),
        )
    authorization_id = uuid.UUID(authorization["authorization_id"])
    async with UnitOfWork(sessionmaker) as uow:
        tranche = await uow.session.scalar(
            select(EscrowTranche).where(
                EscrowTranche.occurrence_key == f"topup:overage:{session_id}:{authorization_id}"
            )
        )
    assert tranche is not None and tranche.status == "PENDING_FUNDING"
    result = await _cancel_job(sessionmaker, job_id, employer, START + dt.timedelta(minutes=20))
    # Both the base principal and the authorized overage are held, not refunded.
    assert len(result["held_for_work_in_progress"]) == 2
    async with UnitOfWork(sessionmaker) as uow:
        refreshed = await uow.session.raw.get_one(EscrowTranche, tranche.id)
    # The authorized overage is neither refunded nor erased by the cancellation.
    assert refreshed.status == "PENDING_FUNDING"
    assert await _tranche_ops(sessionmaker, session_id) == []


# ---------------------------------------------------------------------------
# Acceptance gate §5: two independent additional-hours authorizations
# ---------------------------------------------------------------------------


async def _fund_authorization(
    sessionmaker: Any, session_id: uuid.UUID, authorization_id: uuid.UUID, now: dt.datetime
) -> uuid.UUID:
    """Capture the pre-ordered overage principal exactly as the provider would."""
    async with UnitOfWork(sessionmaker) as uow:
        tranche = await uow.session.scalar(
            select(EscrowTranche).where(
                EscrowTranche.occurrence_key == f"topup:overage:{session_id}:{authorization_id}"
            )
        )
        assert tranche is not None
        order = await uow.session.scalar(
            select(FundingOrder).where(FundingOrder.tranche_id == tranche.id)
        )
        assert order is not None
        order.status = "CAPTURED"
        order.updated_at = now
        uow.session.raw.add(
            PaymentCapture(
                funding_order_id=order.id,
                tranche_id=tranche.id,
                assignment_id=tranche.assignment_id,
                provider="mock",
                provider_payment_id=f"pay:overage:{authorization_id}",
                actual_paise=tranche.amount_paise,
                currency="INR",
                captured_at=now,
                disposition="APPLIED",
            )
        )
        tranche.status = "FUNDED"
        tranche.funded_at = now
        tranche.updated_at = now
        await uow.session.flush()
        # The capture hook is the only writer of the funded fact (never hand-set
        # in a test), exactly as payments/funding.py does after a capture.
        from app.modules.work.lifecycle import on_topup_funded

        await on_topup_funded(uow.session, tranche, now=now)
        tranche_id = tranche.id
    return cast(uuid.UUID, tranche_id)


async def test_two_independent_authorizations_fund_and_release_separately(
    sessionmaker: Any,
) -> None:
    """Two overage increments keep distinct identities, money and replay safety."""
    _employer, worker, _job_id, session_id = await _seed_hourly(
        sessionmaker, payment_mode="ESCROW", fund=True
    )
    employer = await _employer_of(sessionmaker, session_id)
    first = await _authorize(sessionmaker, session_id, employer, 30, "First increment")
    second = await _authorize(sessionmaker, session_id, employer, 45, "Second increment")
    assert first != second
    first_tranche = await _fund_authorization(sessionmaker, session_id, first, START)
    second_tranche = await _fund_authorization(sessionmaker, session_id, second, START)
    assert first_tranche != second_tranche

    # A second authorization can never claim an already-owned tranche.
    from sqlalchemy.exc import IntegrityError

    async with UnitOfWork(sessionmaker) as uow:
        with pytest.raises(IntegrityError) as raised:
            await uow.session.execute(
                text_statement(
                    "INSERT INTO hourly_additional_work_authorizations "
                    "(id, assignment_id, session_id, authorized_minutes, rate_per_hour_paise, "
                    " authorized_by, status, tranche_id, reason, created_at, updated_at) "
                    "SELECT gen_random_uuid(), assignment_id, session_id, authorized_minutes, "
                    "       rate_per_hour_paise, authorized_by, 'PENDING_FUNDING', tranche_id, "
                    "       reason, now(), now() "
                    "FROM hourly_additional_work_authorizations WHERE id = :id"
                ),
                {"id": first},
            )
    assert "uq_hourly_additional_authorizations_tranche" in str(raised.value)

    # 240 contracted + 30 + 45 authorized minutes worked.
    out_at = START + dt.timedelta(minutes=315)
    await _clock(sessionmaker, session_id, worker, START, out_at)
    async with UnitOfWork(sessionmaker) as uow:
        view = await hourly_lifecycle.approve(
            uow.session,
            session_id=session_id,
            actor_id=employer,
            actor_type="employer",
            now=out_at + dt.timedelta(minutes=5),
            settings=_settings(),
        )
    assert view["approved_minutes"] == 240
    assert view["approved_additional_minutes"] == 75
    assert view["outstanding_overage_minutes"] == 0
    # 315 minutes at 10 000/h = 52 500 paise, with no cumulative rounding drift.
    assert view["final_amount_paise"] == 52_500
    async with UnitOfWork(sessionmaker) as uow:
        releases = {
            str(row.tranche_id): row.requested_amount_paise
            for row in (
                await uow.session.execute(
                    select(PaymentOperation).where(
                        PaymentOperation.tranche_id.in_((first_tranche, second_tranche)),
                        PaymentOperation.kind == "RELEASE",
                    )
                )
            )
            .scalars()
            .all()
        }
    # Each authorization released exactly its own funded capacity.
    assert releases == {str(first_tranche): 5_000, str(second_tranche): 7_500}
    for authorization_id in (first, second):
        async with UnitOfWork(sessionmaker) as uow:
            row = await uow.session.raw.get_one(HourlyAdditionalWorkAuthorization, authorization_id)
        assert row.status == "RELEASED"


async def test_additional_funding_after_base_settlement_releases_once(
    sessionmaker: Any,
) -> None:
    """Authorized-but-unfunded overage stays an obligation and pays when funded."""
    _employer, worker, _job_id, session_id = await _seed_hourly(
        sessionmaker, payment_mode="ESCROW", fund=True
    )
    employer = await _employer_of(sessionmaker, session_id)
    authorization_id = await _authorize(sessionmaker, session_id, employer, 60, "Stock overrun")
    out_at = START + dt.timedelta(minutes=270)
    await _clock(sessionmaker, session_id, worker, START, out_at)
    async with UnitOfWork(sessionmaker) as uow:
        view = await hourly_lifecycle.approve(
            uow.session,
            session_id=session_id,
            actor_id=employer,
            actor_type="employer",
            now=out_at + dt.timedelta(minutes=5),
            settings=_settings(),
        )
    # Unfunded overage is visible, never silently dropped and never paid.
    assert view["approved_minutes"] == 240
    assert view["approved_additional_minutes"] == 0
    assert view["outstanding_overage_minutes"] == 30
    assert view["final_amount_paise"] == 40_000

    # Funding the authorization afterwards releases its own capacity exactly once.
    tranche_id = await _fund_authorization(sessionmaker, session_id, authorization_id, out_at)
    async with UnitOfWork(sessionmaker) as uow:
        await hourly_lifecycle.on_hourly_topup_funded(
            uow.session,
            await uow.session.raw.get_one(EscrowTranche, tranche_id),
            now=out_at + dt.timedelta(minutes=10),
        )
    async with UnitOfWork(sessionmaker) as uow:
        await hourly_lifecycle.on_hourly_topup_funded(
            uow.session,
            await uow.session.raw.get_one(EscrowTranche, tranche_id),
            now=out_at + dt.timedelta(minutes=11),
        )
    releases = await _rows(
        sessionmaker,
        select(PaymentOperation).where(
            PaymentOperation.tranche_id == tranche_id,
            PaymentOperation.kind == "RELEASE",
        ),
    )
    assert len(releases) == 1
    assert releases[0].requested_amount_paise == 5_000  # 30 earned overage minutes


async def _authorize(
    sessionmaker: Any,
    session_id: uuid.UUID,
    employer: uuid.UUID,
    minutes: int,
    reason: str,
) -> uuid.UUID:
    async with UnitOfWork(sessionmaker) as uow:
        result = await hourly_lifecycle.authorize_additional_work(
            uow.session,
            session_id=session_id,
            actor_id=employer,
            authorized_minutes=minutes,
            reason=reason,
            now=START - dt.timedelta(minutes=20),
        )
    return uuid.UUID(result["authorization_id"])


async def test_bonus_and_overage_settle_from_their_own_occurrences(
    sessionmaker: Any,
) -> None:
    """A bonus and an overage are distinct money, released once each."""
    employer, worker, _job_id, session_id = await _seed_hourly(
        sessionmaker, payment_mode="ESCROW", fund=True
    )
    authorization_id = await _authorize(sessionmaker, session_id, employer, 30, "Stock overrun")
    overage_tranche = await _fund_authorization(sessionmaker, session_id, authorization_id, START)
    out_at = START + dt.timedelta(minutes=270)
    await _clock(sessionmaker, session_id, worker, START, out_at)
    async with UnitOfWork(sessionmaker) as uow:
        proposal = await hourly_lifecycle.propose_wage_adjustment(
            uow.session,
            session_id=session_id,
            actor_id=employer,
            kind="bonus",
            proposed_minutes=None,
            amount_paise=5_000,
            reason="Bonus for finishing the stock count",
            now=out_at + dt.timedelta(minutes=2),
            settings=_settings(),
        )
        proposal_id = uuid.UUID(proposal["id"])
    async with UnitOfWork(sessionmaker) as uow:
        await hourly_lifecycle.respond_wage_proposal(
            uow.session,
            proposal_id=proposal_id,
            actor_id=worker,
            accept=True,
            now=out_at + dt.timedelta(minutes=3),
            settings=_settings(),
        )
    async with UnitOfWork(sessionmaker) as uow:
        view = await hourly_lifecycle.approve(
            uow.session,
            session_id=session_id,
            actor_id=employer,
            actor_type="employer",
            now=out_at + dt.timedelta(minutes=5),
            settings=_settings(),
        )
    assert view["approved_minutes"] == 240
    assert view["approved_additional_minutes"] == 30
    assert view["outstanding_overage_minutes"] == 0
    assert view["final_amount_paise"] == 50_000  # 40 000 base + 5 000 overage + 5 000 bonus
    bonus_topup = view["bonus_topup"]
    assert bonus_topup is not None

    async with UnitOfWork(sessionmaker) as uow:
        bonus_tranche = await uow.session.scalar(
            select(EscrowTranche).where(EscrowTranche.occurrence_key == f"topup:bonus:{session_id}")
        )
    assert bonus_tranche is not None and bonus_tranche.amount_paise == 5_000
    bonus_id = bonus_tranche.id
    # Fund the bonus after approval: it releases once, from its own principal.
    async with UnitOfWork(sessionmaker) as uow:
        tranche = await uow.session.raw.get_one(EscrowTranche, bonus_id)
        order = await uow.session.scalar(
            select(FundingOrder).where(FundingOrder.tranche_id == bonus_id)
        )
        if order is not None and order.status != "CAPTURED":
            order.status = "CAPTURED"
            order.updated_at = out_at
            uow.session.raw.add(
                PaymentCapture(
                    funding_order_id=order.id,
                    tranche_id=bonus_id,
                    assignment_id=tranche.assignment_id,
                    provider="mock",
                    provider_payment_id=f"pay:bonus:{session_id}",
                    actual_paise=5_000,
                    currency="INR",
                    captured_at=out_at + dt.timedelta(minutes=6),
                    disposition="APPLIED",
                )
            )
        tranche.status = "FUNDED"
        tranche.funded_at = out_at + dt.timedelta(minutes=6)
        tranche.updated_at = out_at + dt.timedelta(minutes=6)
        await uow.session.flush()
        from app.modules.work.lifecycle import on_topup_funded

        await on_topup_funded(uow.session, tranche, now=out_at + dt.timedelta(minutes=6))
        await on_topup_funded(uow.session, tranche, now=out_at + dt.timedelta(minutes=7))

    async with UnitOfWork(sessionmaker) as uow:
        bonus_ops = (
            (
                await uow.session.execute(
                    select(PaymentOperation).where(
                        PaymentOperation.tranche_id == bonus_id,
                        PaymentOperation.kind == "RELEASE",
                    )
                )
            )
            .scalars()
            .all()
        )
    assert [op.requested_amount_paise for op in bonus_ops] == [5_000]
    async with UnitOfWork(sessionmaker) as uow:
        overage_ops = (
            (
                await uow.session.execute(
                    select(PaymentOperation).where(
                        PaymentOperation.tranche_id == overage_tranche,
                        PaymentOperation.kind == "RELEASE",
                    )
                )
            )
            .scalars()
            .all()
        )
        row = await uow.session.raw.get_one(HourlySession, session_id)
    assert [op.requested_amount_paise for op in overage_ops] == [5_000]
    assert row.final_amount_paise == 50_000  # no double counting on replay


async def test_contested_additional_work_holds_settlement_and_conserves_the_ledger(
    sessionmaker: Any,
) -> None:
    """§5: a contested obligation settles only after the dispute resolves.

    240 contracted minutes plus 30 authorized (funded) additional minutes are
    worked. An open FINANCIAL dispute refuses approval — for the manual path and
    for auto-approval — so no money moves while the extra hours are contested.
    Once resolved, the earned wage releases exactly once and every quantity
    (authorized money, funded capacity, earned overage, outstanding balance) is
    separately reconstructable from the ledger and the session view.
    """
    employer, worker, _job_id, session_id = await _seed_hourly(
        sessionmaker, payment_mode="ESCROW", fund=True
    )
    authorization_id = await _authorize(sessionmaker, session_id, employer, 30, "Extra hour")
    await _fund_authorization(sessionmaker, session_id, authorization_id, START)
    out_at = START + dt.timedelta(minutes=270)
    await _clock(sessionmaker, session_id, worker, START, out_at)

    async with UnitOfWork(sessionmaker) as uow:
        assignment_id = await uow.session.scalar(
            select(HourlySession.assignment_id).where(HourlySession.id == session_id)
        )
        assert assignment_id is not None
        uow.session.raw.add(
            Dispute(
                id=uuid.uuid4(),
                kind="FINANCIAL",
                scope_type="hourly_session",
                assignment_id=assignment_id,
                session_id=session_id,
                raised_by=worker,
                raised_by_role="worker",
                against_user_id=employer,
                category="wrong_amount",
                description="contested additional hours",
                status="OPEN",
            )
        )

    # The manual approval and the silent-employer timer both refuse to settle.
    async with UnitOfWork(sessionmaker) as uow:
        with pytest.raises(Conflict) as manual:
            await hourly_lifecycle.approve(
                uow.session,
                session_id=session_id,
                actor_id=employer,
                actor_type="employer",
                now=out_at + dt.timedelta(minutes=5),
                settings=_settings(),
            )
    assert manual.value.details["reason"] == "session_in_dispute"
    from app.modules.work import handlers as work_handlers

    result = await _run_work_handler(
        sessionmaker,
        _HandlerClock(out_at + dt.timedelta(hours=48)),
        work_handlers.auto_approve,
        session_id,
    )
    assert result.noop
    assert (await _session_row(sessionmaker, session_id)).status == "CLOCKED_OUT"
    assert await _tranche_ops(sessionmaker, session_id) == []

    # Resolve the dispute: the earned wage is still intact and settles once.
    async with UnitOfWork(sessionmaker) as uow:
        dispute = await uow.session.scalar(select(Dispute).where(Dispute.session_id == session_id))
        assert dispute is not None
        dispute.status = "RESOLVED"
    async with UnitOfWork(sessionmaker) as uow:
        view = await hourly_lifecycle.approve(
            uow.session,
            session_id=session_id,
            actor_id=employer,
            actor_type="employer",
            now=out_at + dt.timedelta(minutes=10),
            settings=_settings(),
        )
    # Reconstruction of the four separate quantities (§5).
    assert view["worked_minutes"] == 270
    assert view["approved_minutes"] == 240
    assert view["approved_additional_minutes"] == 30
    assert view["additional_authorized_minutes"] == 30
    assert view["additional_funded_minutes"] == 30
    assert view["additional_payable_minutes"] == 30
    assert view["outstanding_overage_minutes"] == 0
    assert view["base_payable_paise"] == 40_000
    assert view["additional_payable_paise"] == 5_000
    assert view["total_earned_paise"] == 45_000
    assert view["final_amount_paise"] == 45_000

    # Ledger conservation: every captured paisa is released, refunded or still
    # held — nothing appears from nowhere and nothing is paid twice.
    async with UnitOfWork(sessionmaker) as uow:
        captures = list(
            (
                await uow.session.execute(
                    select(PaymentCapture).where(
                        PaymentCapture.assignment_id == view["assignment_id"]
                    )
                )
            )
            .scalars()
            .all()
        )
        captures_total = sum(row.actual_paise for row in captures)
    ops = await _tranche_ops(sessionmaker, session_id)
    released = sum(row.requested_amount_paise for row in ops if row.kind == "RELEASE")
    refunded = sum(row.requested_amount_paise for row in ops if row.kind == "REFUND")
    assert captures_total == 45_000
    assert released == 45_000
    assert refunded == 0
    assert released + refunded == captures_total
    async with UnitOfWork(sessionmaker) as uow:
        tranches = list(
            (
                await uow.session.execute(
                    select(EscrowTranche).where(EscrowTranche.session_id == session_id)
                )
            )
            .scalars()
            .all()
        )
    # Approval records the release intent; the provider confirmation is the
    # only writer of the settled fact (see the operations suites for the ack,
    # duplicate-ack and late-confirmation contracts).
    assert {row.status for row in tranches} == {"RELEASING"}
    # One release per tranche, and the authorization is closed exactly once.
    assert len([row for row in ops if row.kind == "RELEASE"]) == len(tranches)
    async with UnitOfWork(sessionmaker) as uow:
        authorization = await uow.session.raw.get_one(
            HourlyAdditionalWorkAuthorization, authorization_id
        )
    assert authorization.status == "RELEASED"

    # A replay of the same approval is idempotent: no second release, no drift.
    async with UnitOfWork(sessionmaker) as uow:
        replay = await hourly_lifecycle.approve(
            uow.session,
            session_id=session_id,
            actor_id=employer,
            actor_type="employer",
            now=out_at + dt.timedelta(minutes=20),
            settings=_settings(),
        )
    assert replay["final_amount_paise"] == 45_000
    assert len(await _tranche_ops(sessionmaker, session_id)) == len(ops)


async def _run_work_handler(sessionmaker: Any, clock: Any, fn: Any, entity_id: uuid.UUID) -> Any:
    """Run one work timer handler in its own transaction (Mode A semantics)."""
    from types import SimpleNamespace

    from app.modules.scheduler.contracts import HandlerResult

    async def _fence() -> bool:
        return True

    async with UnitOfWork(sessionmaker) as uow:
        ctx = SimpleNamespace(
            session=uow.session,
            clock=clock,
            settings=_settings(),
            claim=SimpleNamespace(action_type=fn.__name__, entity_id=entity_id, payload={}),
            fence=_fence,
            done=lambda **result: HandlerResult(result=result),
            noop=lambda note: HandlerResult(result={"noop": note}, noop=True),
        )
        return await fn(ctx)


class _HandlerClock:
    """Minimal clock for timer handlers that read ``now`` from the context."""

    def __init__(self, now: dt.datetime) -> None:
        self._now = now

    def now(self) -> dt.datetime:
        return self._now


async def test_hourly_timer_inventory_matches_the_documented_contract(
    sessionmaker: Any,
) -> None:
    """§7: one canonical hourly timer inventory, no deprecated alias anywhere."""
    from app.modules.scheduler.handlers import production_registry
    from app.modules.work.lifecycle import schedule_activation

    registry = production_registry()
    registered = set(registry.action_types())
    # O5': SESSION_REMINDER is the canonical reminder; the Part M8 alias is not
    # registered, so it can never run even if a stale row existed.
    assert "SESSION_REMINDER" in registered
    assert "HOURLY_CLOCK_OUT_REMINDER" not in registered
    assert "HOURLY_CLOCK_OUT_OVERDUE" in registered
    assert {
        "NO_SHOW_REMINDER",
        "NO_SHOW_DECLARE",
        "APPROVAL_REMINDER_12H",
        "APPROVAL_REMINDER_22H",
        "AUTO_APPROVE",
        "WAGE_PROPOSAL_EXPIRE",
        "NO_SHOW_DECISION_EXPIRE",
    } <= registered

    _employer, worker, _job_id, session_id = await _seed_hourly(sessionmaker)
    async with UnitOfWork(sessionmaker) as uow:
        session_row = await uow.session.raw.get_one(HourlySession, session_id)
        assignment = await uow.session.raw.get_one(BookingAssignment, session_row.assignment_id)
        await schedule_activation(
            uow.session, assignment, START - dt.timedelta(hours=3), settings=_settings()
        )
    armed = {
        row.action_type
        for row in await _rows(
            sessionmaker,
            select(ScheduledAction).where(
                ScheduledAction.entity_id == session_id,
                ScheduledAction.status == "pending",
            ),
        )
    }
    assert armed == {
        # §7 correction: the "start + 2h remind both parties" timer now really is
        # armed for an hourly session (it previously existed only as a handler).
        "NO_SHOW_REMINDER",
        "NO_SHOW_DECLARE",
        "SESSION_REMINDER",
        "HOURLY_CLOCK_OUT_OVERDUE",
    }

    # Clock-out replaces the attendance timers with the approval cycle, and the
    # clock-out reminder never survives as a second, competing nudge.
    async with UnitOfWork(sessionmaker) as uow:
        await hourly_lifecycle.clock_in(
            uow.session, session_id=session_id, actor_id=worker, now=START
        )
    out_at = START + dt.timedelta(minutes=60)
    async with UnitOfWork(sessionmaker) as uow:
        await hourly_lifecycle.clock_out(
            uow.session, session_id=session_id, actor_id=worker, now=out_at
        )
    pending = {
        row.action_type
        for row in await _rows(
            sessionmaker,
            select(ScheduledAction).where(
                ScheduledAction.entity_id == session_id,
                ScheduledAction.status == "pending",
            ),
        )
    }
    assert pending == {
        "APPROVAL_REMINDER_12H",
        "APPROVAL_REMINDER_22H",
        "AUTO_APPROVE",
    }
    assert "SESSION_REMINDER" not in pending
    assert "HOURLY_CLOCK_OUT_OVERDUE" not in pending


async def test_approval_after_cancellation_records_the_wage_without_repaying(
    sessionmaker: Any,
) -> None:
    """§4/§8: a cancelled post-clock-out session still converges to a paid record.

    The cancellation settles the earned minutes and refunds the remainder. A
    later approval (manual, or the AUTO_APPROVE timer) must then record that
    outcome — never re-release the same principal, and never fail with an
    internal capacity conflict that would leave the session permanently
    CLOCKED_OUT and unreportable.
    """
    employer, worker, job_id, session_id = await _seed_hourly(
        sessionmaker, payment_mode="ESCROW", fund=True
    )
    await _clock(sessionmaker, session_id, worker, START, START + dt.timedelta(minutes=61))
    await _cancel_job(sessionmaker, job_id, employer, START + dt.timedelta(minutes=70))
    ops = await _tranche_ops(sessionmaker, session_id)
    assert sorted((op.kind, op.requested_amount_paise) for op in ops) == [
        ("REFUND", BASE_AMOUNT - 10_167),
        ("RELEASE", 10_167),
    ]

    before_ops = sorted((str(op.id), op.kind, op.requested_amount_paise) for op in ops)
    async with UnitOfWork(sessionmaker) as uow:
        view = await hourly_lifecycle.approve(
            uow.session,
            session_id=session_id,
            actor_id=employer,
            actor_type="employer",
            now=START + dt.timedelta(minutes=80),
            settings=_settings(),
        )
    assert view["status"] == "APPROVED"
    assert view["approved_minutes"] == 61
    assert view["final_amount_paise"] == 10_167
    assert view["payment_state"] == "SETTLED"
    # Exactly the same two operations: the wage was already settled.
    after_ops = sorted(
        (str(op.id), op.kind, op.requested_amount_paise)
        for op in await _tranche_ops(sessionmaker, session_id)
    )
    assert after_ops == before_ops
    async with UnitOfWork(sessionmaker) as uow:
        captures = list(
            (
                await uow.session.execute(
                    select(PaymentCapture).where(
                        PaymentCapture.assignment_id == view["assignment_id"]
                    )
                )
            )
            .scalars()
            .all()
        )
    assert sum(row.actual_paise for row in captures) == BASE_AMOUNT

    # Replaying the approval is idempotent and still moves no money.
    async with UnitOfWork(sessionmaker) as uow:
        again = await hourly_lifecycle.approve(
            uow.session,
            session_id=session_id,
            actor_id=employer,
            actor_type="employer",
            now=START + dt.timedelta(minutes=90),
            settings=_settings(),
        )
    assert again["final_amount_paise"] == 10_167
    replay_ops = sorted(
        (str(op.id), op.kind, op.requested_amount_paise)
        for op in await _tranche_ops(sessionmaker, session_id)
    )
    assert replay_ops == before_ops
