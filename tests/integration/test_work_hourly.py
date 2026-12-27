"""Prompt 16 hourly work execution integration tests on real PostgreSQL."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

import pytest
from app.core.errors import Conflict
from app.core.uow import UnitOfWork
from app.db.models.jobs import BookingAssignment, Job
from app.db.models.work import HourlySession, HourlySessionEvent
from app.modules.work import bootstrap as work_bootstrap
from app.modules.work import hourly_lifecycle
from sqlalchemy import select

from tests.integration.requests_support import make_employer, make_worker, reference_data

pytestmark = pytest.mark.integration

UTC = dt.UTC
START = dt.datetime(2026, 12, 28, 3, 30, 0, tzinfo=UTC)  # 09:00 Asia/Kolkata
END = dt.datetime(2026, 12, 28, 7, 30, 0, tzinfo=UTC)  # 13:00 Asia/Kolkata
RATE = 10_000  # ₹100.00/hr


def _settings(**overrides: Any) -> Any:
    """Synthetic policy fixtures (O1A): a typed floor, never an invented rate."""
    from tests.integration.discovery_support import StubSettings

    return StubSettings(**{"WAGE_FLOOR_PER_HOUR_PAISE": 5_000, **overrides})


async def _seed_hourly(
    sessionmaker: Any,
    *,
    payment_mode: str = "RECORD_ONLY",
    start_at: dt.datetime = START,
    end_at: dt.datetime = END,
    rate: int = RATE,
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
        from decimal import Decimal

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
            status="booked",
            accepted_at=start_at - dt.timedelta(days=1),
            booking_deadline=start_at - dt.timedelta(hours=1),
            terms_snapshot={
                "no_show_declare_seconds": 14400,
                "no_show_reminder_seconds": 7200,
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
    return employer, worker, job_id, hourly_id


async def test_hourly_happy_path_with_rounding_and_no_unilateral_reduction(
    sessionmaker: Any,
) -> None:
    employer, worker, _job_id, session_id = await _seed_hourly(sessionmaker)

    async with UnitOfWork(sessionmaker) as uow:
        view = await hourly_lifecycle.on_the_way(
            uow.session,
            session_id=session_id,
            actor_id=worker,
            now=START - dt.timedelta(minutes=30),
        )
        assert view["status"] == "ON_THE_WAY"

    async with UnitOfWork(sessionmaker) as uow:
        view = await hourly_lifecycle.clock_in(
            uow.session, session_id=session_id, actor_id=worker, now=START
        )
        assert view["status"] == "CLOCKED_IN"
        assert view["clock_in_at"] == START.isoformat()

    # Duplicate clock-in rejected
    async with UnitOfWork(sessionmaker) as uow:
        with pytest.raises(Conflict):
            await hourly_lifecycle.clock_in(
                uow.session,
                session_id=session_id,
                actor_id=worker,
                now=START + dt.timedelta(minutes=1),
            )

    # Employer confirms clock-in
    async with UnitOfWork(sessionmaker) as uow:
        view = await hourly_lifecycle.confirm_clock_in(
            uow.session,
            session_id=session_id,
            actor_id=employer,
            actor_type="employer",
            now=START + dt.timedelta(minutes=5),
        )
        assert view["clock_in_confirmed_by"] == "employer"

    # Clock out at 60m30s -> rounds HALF_UP to 61 minutes (10_167 paise)
    out_at = START + dt.timedelta(minutes=60, seconds=30)
    async with UnitOfWork(sessionmaker) as uow:
        view = await hourly_lifecycle.clock_out(
            uow.session, session_id=session_id, actor_id=worker, now=out_at
        )
        assert view["status"] == "CLOCKED_OUT"
        assert view["worked_minutes"] == 61
        assert view["payable_minutes"] == 61
        # D-1: the funding anchor is immutable; clock-out never rewrites it.
        assert view["computed_amount_paise"] == 40_000

    # Unilateral reduction refused
    async with UnitOfWork(sessionmaker) as uow:
        with pytest.raises(Conflict):
            await hourly_lifecycle.approve(
                uow.session,
                session_id=session_id,
                actor_id=employer,
                actor_type="employer",
                now=out_at + dt.timedelta(minutes=10),
                approved_minutes=30,
            )

    # Full approval succeeds and sets RECORD_ONLY payment_state=DUE
    async with UnitOfWork(sessionmaker) as uow:
        view = await hourly_lifecycle.approve(
            uow.session,
            session_id=session_id,
            actor_id=employer,
            actor_type="employer",
            now=out_at + dt.timedelta(minutes=15),
        )
        assert view["status"] == "APPROVED"
        assert view["approved_minutes"] == 61
        assert view["final_amount_paise"] == 10_167
        assert view["payment_state"] == "DUE"


async def test_hourly_wage_proposal_accept_and_reduced_approval(sessionmaker: Any) -> None:
    employer, worker, _job_id, session_id = await _seed_hourly(sessionmaker)

    async with UnitOfWork(sessionmaker) as uow:
        await hourly_lifecycle.clock_in(
            uow.session, session_id=session_id, actor_id=worker, now=START
        )
    out_at = START + dt.timedelta(minutes=60)
    async with UnitOfWork(sessionmaker) as uow:
        await hourly_lifecycle.clock_out(
            uow.session, session_id=session_id, actor_id=worker, now=out_at
        )
    # Propose reduction from 60 min (10_000p) to 30 min (5_000p) -> delta 5_000p
    async with UnitOfWork(sessionmaker) as uow:
        prop = await hourly_lifecycle.propose_wage_adjustment(
            uow.session,
            session_id=session_id,
            actor_id=employer,
            kind="reduce",
            proposed_minutes=30,
            amount_paise=5_000,
            reason="Agreed half hour",
            expires_at=out_at + dt.timedelta(hours=12),
            now=out_at + dt.timedelta(minutes=5),
            settings=_settings(),
        )
        proposal_id = uuid.UUID(prop["id"])
    # Worker accepts explicitly
    async with UnitOfWork(sessionmaker) as uow:
        resp = await hourly_lifecycle.respond_wage_proposal(
            uow.session,
            proposal_id=proposal_id,
            actor_id=worker,
            accept=True,
            now=out_at + dt.timedelta(minutes=10),
        )
        assert resp["status"] == "ACCEPTED"
        # D-5: the accepted reduction is a minute ceiling, not a money deduction.
        assert resp["wage_adjustment_paise"] == 0
    # Now employer can approve 30 minutes
    async with UnitOfWork(sessionmaker) as uow:
        view = await hourly_lifecycle.approve(
            uow.session,
            session_id=session_id,
            actor_id=employer,
            actor_type="employer",
            now=out_at + dt.timedelta(minutes=15),
            approved_minutes=30,
        )
        assert view["status"] == "APPROVED"
        assert view["approved_minutes"] == 30
        assert view["final_amount_paise"] == 5_000


async def test_hourly_no_show_and_missing_clock_out_recovery(sessionmaker: Any) -> None:
    _employer, _worker, _job_id, s_no_show = await _seed_hourly(sessionmaker)
    # Cutoff before 4h refused
    async with UnitOfWork(sessionmaker) as uow:
        with pytest.raises(Conflict):
            await hourly_lifecycle.declare_no_show(
                uow.session,
                session_id=s_no_show,
                actor_id=None,
                actor_type="system",
                now=START + dt.timedelta(hours=2),
            )
    # At cutoff succeeds and stores no_show_declared_at
    async with UnitOfWork(sessionmaker) as uow:
        view = await hourly_lifecycle.declare_no_show(
            uow.session,
            session_id=s_no_show,
            actor_id=None,
            actor_type="system",
            now=END,
        )
        assert view["status"] == "NO_SHOW"
        assert view["no_show_declared_at"] == END.isoformat()

    # Missing clock-out reminder & overdue escalation
    _e2, w2, _j2, s_missing = await _seed_hourly(sessionmaker)
    async with UnitOfWork(sessionmaker) as uow:
        await hourly_lifecycle.clock_in(uow.session, session_id=s_missing, actor_id=w2, now=START)
    async with UnitOfWork(sessionmaker) as uow:
        await hourly_lifecycle.clock_out_reminder(uow.session, session_id=s_missing, now=END)
    async with UnitOfWork(sessionmaker) as uow:
        view = await hourly_lifecycle.clock_out_overdue(
            uow.session, session_id=s_missing, now=END + dt.timedelta(hours=24)
        )
        assert view["status"] == "CLOCKED_IN"
        assert view["response_overdue"] is True
        events = (
            (
                await uow.session.execute(
                    select(HourlySessionEvent).where(HourlySessionEvent.session_id == s_missing)
                )
            )
            .scalars()
            .all()
        )
        keys = {e.event_key for e in events}
        assert f"hourly:{s_missing}:clock_out_reminder" in keys
        assert f"hourly:{s_missing}:clock_out_overdue" in keys
