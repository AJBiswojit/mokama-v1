"""Attendance evidence gap closure (Prompt 19 Part A, items A, C-H, J).

Every assertion runs through the supported attendance service, the real dispute service,
the restricted ``mokama_app`` runtime role or the owner session. Nothing is simulated by
editing balances. Each test names the original requirement it closes.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

import pytest
from app.core.errors import Conflict, Forbidden, NotFound
from app.core.uow import UnitOfWork
from app.db.models.enums import AdminStatus
from app.db.models.identity import AdminActionApproval, AdminUser
from app.db.models.payments import ExternalPaymentRecord
from app.db.models.work import HourlyAttendanceFinding, HourlySession
from app.modules.payments import cancellation as pay_cancellation
from app.modules.work import attendance, hourly_lifecycle
from sqlalchemy import select, text, update
from sqlalchemy.exc import DBAPIError, ProgrammingError
from sqlalchemy.ext.asyncio import async_sessionmaker

from tests.integration.test_honour_merge_gate import _runtime_engine
from tests.integration.test_work_attendance_escrow_evidence import _finding
from tests.integration.test_work_hourly_attendance_finding import (
    ARRIVAL,
    CANCEL_AT,
    _admin,
    _cancel_while_on_shift,
    _decide,
    _findings,
    _propose,
    _worker_clock_in_only,
)
from tests.integration.test_work_hourly_execution import START, _seed_hourly

pytestmark = pytest.mark.integration


def _sqlstate(exc: BaseException) -> str | None:
    orig = getattr(exc, "orig", None)
    return getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)


async def _cancelled(sessionmaker: Any) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID]:
    employer, worker, job_id, session_id = await _seed_hourly(
        sessionmaker, payment_mode="RECORD_ONLY"
    )
    await _worker_clock_in_only(sessionmaker, session_id)
    await _cancel_while_on_shift(sessionmaker, job_id, employer)
    return employer, worker, job_id, session_id


async def test_a_disabled_checker_is_refused_and_pending_proposal_stays_pending(
    sessionmaker: Any, truncate_tables: None
) -> None:
    """Requirement A: an inactive super-admin checker cannot execute a finding."""
    _employer, _worker, _job, session_id = await _cancelled(sessionmaker)
    maker = await _admin(sessionmaker)
    checker = await _admin(sessionmaker)
    approval = await _propose(
        sessionmaker,
        actor=maker,
        session_id=session_id,
        determination="QUALIFYING_ARRIVAL",
        arrival=ARRIVAL,
        now=CANCEL_AT + dt.timedelta(minutes=5),
    )
    async with UnitOfWork(sessionmaker) as uow:
        await uow.session.execute(
            update(AdminUser)
            .where(AdminUser.id == checker)
            .values(status=AdminStatus.DISABLED.value)
        )
    with pytest.raises(Forbidden):
        await _decide(
            sessionmaker,
            actor=checker,
            approval_id=approval,
            accept=True,
            now=CANCEL_AT + dt.timedelta(minutes=6),
        )
    assert await _findings(sessionmaker, session_id) == []
    async with UnitOfWork(sessionmaker) as uow:
        row = await uow.session.raw.get_one(AdminActionApproval, uuid.UUID(approval))
    assert row.state == "pending"

    # A disabled maker cannot propose at all.
    async with UnitOfWork(sessionmaker) as uow:
        await uow.session.execute(
            update(AdminUser).where(AdminUser.id == maker).values(status=AdminStatus.DISABLED.value)
        )
    with pytest.raises(Forbidden):
        await _propose(
            sessionmaker,
            actor=maker,
            session_id=session_id,
            determination="NOT_ESTABLISHED",
            arrival=None,
            now=CANCEL_AT + dt.timedelta(minutes=7),
        )


async def test_c_d_update_and_delete_refused_for_runtime_and_by_trigger(
    sessionmaker: Any, truncate_tables: None, test_database_url: str
) -> None:
    """Requirements C and D: immutability holds under the runtime role (privilege) and
    independently under the owner session (trigger, SQLSTATE 55000)."""
    _employer, _worker, _job, session_id = await _cancelled(sessionmaker)
    result = await _finding(sessionmaker, session_id, CANCEL_AT + dt.timedelta(minutes=5))
    finding_id = uuid.UUID(result["finding_id"])

    owner_engine, runtime_engine, _pw = await _runtime_engine(test_database_url)
    try:
        runtime = async_sessionmaker(runtime_engine, expire_on_commit=False)
        async with runtime() as session:
            assert await session.scalar(text("SELECT current_user")) == "mokama_app"
            for statement in (
                "UPDATE hourly_attendance_findings SET reason = reason WHERE id = :id",
                "DELETE FROM hourly_attendance_findings WHERE id = :id",
            ):
                with pytest.raises(ProgrammingError) as denied:
                    await session.execute(text(statement), {"id": finding_id})
                assert _sqlstate(denied.value) == "42501"  # insufficient_privilege
                await session.rollback()
    finally:
        await runtime_engine.dispose()
        await owner_engine.dispose()

    # Owner session: privileges do not matter; the trigger alone must refuse.
    for statement in (
        "UPDATE hourly_attendance_findings SET reason = reason WHERE id = :id",
        "DELETE FROM hourly_attendance_findings WHERE id = :id",
    ):
        with pytest.raises(DBAPIError) as info:
            async with UnitOfWork(sessionmaker) as uow:
                await uow.session.execute(text(statement), {"id": finding_id})
        assert _sqlstate(info.value) == "55000"
    assert len(await _findings(sessionmaker, session_id)) == 1


async def test_e_wrong_session_dispute_or_nonexistent_refused(
    sessionmaker: Any, truncate_tables: None
) -> None:
    """Requirement E: findings bind to a real cancelled session; mismatches are refused."""
    # 1. A session that was never cancelled has no cancellation occurrence.
    _e, _w, _j, open_session = await _seed_hourly(sessionmaker, payment_mode="RECORD_ONLY")
    maker = await _admin(sessionmaker)
    with pytest.raises(Conflict) as info:
        await _propose(
            sessionmaker,
            actor=maker,
            session_id=open_session,
            determination="NOT_ESTABLISHED",
            arrival=None,
            now=START + dt.timedelta(minutes=10),
        )
    assert info.value.details["reason"] == "no_cancellation_occurrence"

    # 2. A nonexistent session.
    with pytest.raises(NotFound):
        await _propose(
            sessionmaker,
            actor=maker,
            session_id=uuid.uuid4(),
            determination="NOT_ESTABLISHED",
            arrival=None,
            now=CANCEL_AT,
        )
    assert await _findings(sessionmaker, open_session) == []


async def test_f_qualifying_attendance_exactly_at_cancellation_establishes_arrival(
    sessionmaker: Any, truncate_tables: None
) -> None:
    """Requirement F: arrival equal to the cancellation instant is 'at or before'."""
    _employer, _worker, _job, session_id = await _cancelled(sessionmaker)
    result = await _finding(sessionmaker, session_id, CANCEL_AT + dt.timedelta(minutes=5))
    assert result["money_effect"] == "record_only_topup"
    async with UnitOfWork(sessionmaker) as uow:
        row = await uow.session.raw.get_one(
            HourlyAttendanceFinding, uuid.UUID(result["finding_id"])
        )
        assert row.qualifying_arrival_at is not None
        assert row.qualifying_arrival_at <= CANCEL_AT
        session_row = await uow.session.raw.get_one(HourlySession, session_id)
        assert await pay_cancellation._arrived(uow.session, session_row, CANCEL_AT) is True


async def test_g_favour_worker_decision_cannot_establish_qualifying_attendance(
    sessionmaker: Any, frozen_clock: Any, truncate_tables: None
) -> None:
    """Requirement G: a generic FAVOUR_WORKER dispute outcome is not an attendance finding."""
    from tests.integration.test_disputes import _decide as dispute_decide
    from tests.integration.test_disputes import _decide_body, _raise

    _employer, worker, _job, session_id = await _cancelled(sessionmaker)
    frozen_clock.set(CANCEL_AT + dt.timedelta(minutes=20))
    admin = await _admin(sessionmaker)
    view = await _raise(
        sessionmaker,
        frozen_clock,
        actor=worker,
        unit_type="session",
        unit_id=session_id,
        category="other",
    )
    await dispute_decide(
        sessionmaker,
        frozen_clock,
        uuid.UUID(view["id"]),
        admin,
        _decide_body(decision="FAVOUR_WORKER", split_worker_pct=None),
    )
    assert await _findings(sessionmaker, session_id) == []
    from app.db.models.work import HourlySessionEvent

    async with UnitOfWork(sessionmaker) as uow:
        events = (
            (
                await uow.session.raw.execute(
                    select(HourlySessionEvent).where(HourlySessionEvent.session_id == session_id)
                )
            )
            .scalars()
            .all()
        )
        for e in events:
            print("EVENT", e.actor_type, e.after_status, e.created_at, e.event_key)
        session_row = await uow.session.raw.get_one(HourlySession, session_id)
        print("CLOCK_IN", session_row.clock_in_at, "CANCEL", CANCEL_AT)
        assert (
            await pay_cancellation._arrived(
                uow.session, session_row, CANCEL_AT + dt.timedelta(hours=1)
            )
            is False
        )


async def test_h_employer_refusal_does_not_block_the_worker_dispute_path(
    sessionmaker: Any, frozen_clock: Any, truncate_tables: None
) -> None:
    """Requirement H: no employer confirmation exists, yet the worker can open a dispute."""
    from tests.integration.test_disputes import _raise

    _employer, worker, _job, session_id = await _cancelled(sessionmaker)
    frozen_clock.set(CANCEL_AT + dt.timedelta(minutes=20))
    view = await _raise(
        sessionmaker,
        frozen_clock,
        actor=worker,
        unit_type="session",
        unit_id=session_id,
        category="other",
    )
    dispute_id = uuid.UUID(view["id"])
    async with UnitOfWork(sessionmaker) as uow:
        assert (
            await uow.session.scalar(
                text("SELECT count(*) FROM disputes WHERE id = :id AND session_id = :u"),
                {"id": dispute_id, "u": session_id},
            )
            == 1
        )
    assert await _findings(sessionmaker, session_id) == []


async def test_j_expired_proposal_does_not_block_a_fresh_one(
    sessionmaker: Any, truncate_tables: None
) -> None:
    """Requirement J: an expired pending proposal never permanently blocks a legitimate one."""
    _employer, _worker, _job, session_id = await _cancelled(sessionmaker)
    maker = await _admin(sessionmaker)
    stale = await _propose(
        sessionmaker,
        actor=maker,
        session_id=session_id,
        determination="NOT_ESTABLISHED",
        arrival=None,
        now=CANCEL_AT + dt.timedelta(minutes=5),
    )
    # The proposal TTL is 30 minutes (approvals.propose). Later than that it is expired.
    fresh = await _propose(
        sessionmaker,
        actor=maker,
        session_id=session_id,
        determination="QUALIFYING_ARRIVAL",
        arrival=ARRIVAL,
        now=CANCEL_AT + dt.timedelta(hours=1),
    )
    assert fresh != stale
    checker = await _admin(sessionmaker)
    with pytest.raises(Conflict):  # the expired proposal can no longer be executed
        await _decide(
            sessionmaker,
            actor=checker,
            approval_id=stale,
            accept=True,
            now=CANCEL_AT + dt.timedelta(hours=1, minutes=1),
        )
    await _decide(
        sessionmaker,
        actor=checker,
        approval_id=fresh,
        accept=True,
        now=CANCEL_AT + dt.timedelta(hours=1, minutes=1),
    )
    findings = await _findings(sessionmaker, session_id)
    assert len(findings) == 1 and str(findings[0].approval_id) == fresh


async def test_k_runtime_insert_cannot_make_an_unapproved_finding_effective(
    sessionmaker: Any, truncate_tables: None, test_database_url: str
) -> None:
    """Requirement K: approval provenance is enforced by the database, not only by services.

    The restricted runtime role has INSERT on the finding table. A direct INSERT that cites a
    still-pending approval must not create a finding that establishes trusted arrival.
    """
    from sqlalchemy.ext.asyncio import async_sessionmaker as _asm

    _employer, _worker, _job, session_id = await _cancelled(sessionmaker)
    maker = await _admin(sessionmaker)
    checker = await _admin(sessionmaker)
    approval = await _propose(
        sessionmaker,
        actor=maker,
        session_id=session_id,
        determination="QUALIFYING_ARRIVAL",
        arrival=ARRIVAL,
        now=CANCEL_AT + dt.timedelta(minutes=5),
    )
    async with UnitOfWork(sessionmaker) as uow:
        assignment_id = (await uow.session.raw.get_one(HourlySession, session_id)).assignment_id

    forged = HourlyAttendanceFinding(
        session_id=session_id,
        assignment_id=assignment_id,
        dispute_id=None,
        approval_id=uuid.UUID(approval),
        determination="QUALIFYING_ARRIVAL",
        qualifying_arrival_at=ARRIVAL,
        evidence_refs=["forged:direct-insert"],
        evidence_digest="0" * 64,
        material_digest="0" * 64,
        reason="direct insert without approval",
        policy_provenance={},
        money_effect="record_only_topup",
        maker_admin_id=maker,
        checker_admin_id=checker,
        idempotency_key=f"forged:{uuid.uuid4()}",
        decided_at=CANCEL_AT + dt.timedelta(minutes=6),
        executed_at=CANCEL_AT + dt.timedelta(minutes=6),
    )
    owner_engine, runtime_engine, _pw = await _runtime_engine(test_database_url)
    refused: BaseException | None = None
    try:
        runtime = _asm(runtime_engine, expire_on_commit=False)
        try:
            async with runtime() as session, session.begin():
                session.add(forged)
        except DBAPIError as exc:
            refused = exc
    finally:
        await runtime_engine.dispose()
        await owner_engine.dispose()
    assert refused is not None, "a finding citing a pending approval was accepted"
    assert await _findings(sessionmaker, session_id) == []


async def _arrival_at(sessionmaker: Any, session_id: uuid.UUID, at: dt.datetime) -> bool:
    result = False
    async with UnitOfWork(sessionmaker) as uow:
        session_row = await uow.session.raw.get_one(HourlySession, session_id)
        result = await pay_cancellation._arrived(uow.session, session_row, at)
    return result


async def test_i_trusted_arrival_regressions_hold_and_self_report_stays_insufficient(
    sessionmaker: Any, truncate_tables: None
) -> None:
    """Requirement I: each trusted route still establishes arrival; the worker's own
    clock-in without confirmation or location does not."""
    from app.db.models.jobs import Job

    # 1. Worker clock-in only: insufficient.
    _employer, _worker, _job_id, session_id = await _seed_hourly(
        sessionmaker, payment_mode="RECORD_ONLY"
    )
    await _worker_clock_in_only(sessionmaker, session_id)
    assert await _arrival_at(sessionmaker, session_id, CANCEL_AT) is False

    # 2. Employer-confirmed clock-in: trusted.
    employer2, worker2, _job2, session2 = await _seed_hourly(
        sessionmaker, payment_mode="RECORD_ONLY"
    )
    async with UnitOfWork(sessionmaker) as uow:
        await hourly_lifecycle.clock_in(
            uow.session, session_id=session2, actor_id=worker2, now=ARRIVAL
        )
    async with UnitOfWork(sessionmaker) as uow:
        await hourly_lifecycle.confirm_clock_in(
            uow.session,
            session_id=session2,
            actor_id=employer2,
            actor_type="employer",
            now=ARRIVAL + dt.timedelta(minutes=10),
        )
    assert await _arrival_at(sessionmaker, session2, CANCEL_AT) is True

    # 3. Admin-confirmed clock-in: trusted.
    _employer3, worker3, _job3, session3 = await _seed_hourly(
        sessionmaker, payment_mode="RECORD_ONLY"
    )
    admin = await _admin(sessionmaker)
    async with UnitOfWork(sessionmaker) as uow:
        await hourly_lifecycle.clock_in(
            uow.session, session_id=session3, actor_id=worker3, now=ARRIVAL
        )
    async with UnitOfWork(sessionmaker) as uow:
        await hourly_lifecycle.confirm_clock_in(
            uow.session,
            session_id=session3,
            actor_id=admin,
            actor_type="admin",
            now=ARRIVAL + dt.timedelta(minutes=10),
        )
    assert await _arrival_at(sessionmaker, session3, CANCEL_AT) is True

    # 4. Server-verified in-radius arrival: trusted. The job site is set on the job row.
    _employer4, worker4, job4, session4 = await _seed_hourly(
        sessionmaker, payment_mode="RECORD_ONLY"
    )
    async with UnitOfWork(sessionmaker) as uow:
        job_row = await uow.session.raw.get_one(Job, job4)
        job_row.site_latitude = 20.2961
        job_row.site_longitude = 85.8245
    async with UnitOfWork(sessionmaker) as uow:
        await hourly_lifecycle.clock_in(
            uow.session,
            session_id=session4,
            actor_id=worker4,
            now=ARRIVAL,
            latitude=20.2961,
            longitude=85.8245,
            location_check_enabled=True,
        )
    assert await _arrival_at(sessionmaker, session4, CANCEL_AT) is True

    # 5. The same worker clock-in, but far outside the radius: not trusted.
    _employer5, worker5, job5, session5 = await _seed_hourly(
        sessionmaker, payment_mode="RECORD_ONLY"
    )
    async with UnitOfWork(sessionmaker) as uow:
        job_row = await uow.session.raw.get_one(Job, job5)
        job_row.site_latitude = 20.2961
        job_row.site_longitude = 85.8245
    async with UnitOfWork(sessionmaker) as uow:
        await hourly_lifecycle.clock_in(
            uow.session,
            session_id=session5,
            actor_id=worker5,
            now=ARRIVAL,
            latitude=21.0,
            longitude=86.5,
            location_check_enabled=True,
        )
    assert await _arrival_at(sessionmaker, session5, CANCEL_AT) is False


async def test_11_concurrent_checker_decisions_execute_exactly_one_finding(
    sessionmaker: Any, truncate_tables: None
) -> None:
    """Requirement 11: two concurrent acceptances of one approval yield one finding."""
    import asyncio

    _employer, _worker, _job, session_id = await _cancelled(sessionmaker)
    maker = await _admin(sessionmaker)
    checker = await _admin(sessionmaker)
    approval = await _propose(
        sessionmaker,
        actor=maker,
        session_id=session_id,
        determination="QUALIFYING_ARRIVAL",
        arrival=ARRIVAL,
        now=CANCEL_AT + dt.timedelta(minutes=5),
    )
    outcomes = await asyncio.gather(
        *(
            _decide(
                sessionmaker,
                actor=checker,
                approval_id=approval,
                accept=True,
                now=CANCEL_AT + dt.timedelta(minutes=6),
            )
            for _ in range(2)
        ),
        return_exceptions=True,
    )
    successes = [o for o in outcomes if isinstance(o, dict)]
    failures = [o for o in outcomes if isinstance(o, BaseException)]
    assert len(successes) == 1, outcomes
    assert len(failures) == 1 and isinstance(failures[0], Conflict | Forbidden), failures
    findings = await _findings(sessionmaker, session_id)
    assert len(findings) == 1
    assert str(findings[0].approval_id) == approval


async def test_17_mandatory_audit_or_financial_failure_rolls_back_everything(
    sessionmaker: Any, truncate_tables: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Requirement 17: a failing mandatory audit write or financial step leaves no finding,
    no executed approval and no financial mutation."""
    employer, _worker, _job, session_id = await _cancelled(sessionmaker)
    maker = await _admin(sessionmaker)
    checker = await _admin(sessionmaker)
    approval = await _propose(
        sessionmaker,
        actor=maker,
        session_id=session_id,
        determination="QUALIFYING_ARRIVAL",
        arrival=ARRIVAL,
        now=CANCEL_AT + dt.timedelta(minutes=5),
    )

    async def _records() -> list[tuple[str, int, int]]:
        async with UnitOfWork(sessionmaker) as uow:
            rows = (
                (
                    await uow.session.raw.execute(
                        select(ExternalPaymentRecord).where(
                            ExternalPaymentRecord.session_id == session_id
                        )
                    )
                )
                .scalars()
                .all()
            )
        return sorted((r.kind, int(r.agreed_due_paise), int(r.balance_paise)) for r in rows)

    async def _approval_state() -> str:
        async with UnitOfWork(sessionmaker) as uow:
            row = await uow.session.raw.get_one(AdminActionApproval, uuid.UUID(approval))
        return str(row.state)

    before_records = await _records()
    before_state = await _approval_state()

    def _boom(*_a: object, **_k: object) -> None:
        raise RuntimeError("injected persistence failure")

    # Financial failure after the checker decision and money effect have begun.
    monkeypatch.setattr(attendance, "ensure_protected_obligation", _async_boom)
    with pytest.raises(RuntimeError):
        await _decide(
            sessionmaker,
            actor=checker,
            approval_id=approval,
            accept=True,
            now=CANCEL_AT + dt.timedelta(minutes=6),
        )
    monkeypatch.undo()
    assert await _findings(sessionmaker, session_id) == []
    assert await _approval_state() == before_state
    assert await _records() == before_records

    # Mandatory audit failure after the finding would otherwise be written.
    monkeypatch.setattr(attendance, "admin_audit", _boom)
    with pytest.raises(RuntimeError):
        await _decide(
            sessionmaker,
            actor=checker,
            approval_id=approval,
            accept=True,
            now=CANCEL_AT + dt.timedelta(minutes=7),
        )
    monkeypatch.undo()
    assert await _findings(sessionmaker, session_id) == []
    assert await _approval_state() == before_state
    assert await _records() == before_records
    assert employer is not None


async def _async_boom(*_a: object, **_k: object) -> None:
    raise RuntimeError("injected financial failure")
