"""Attendance adjudication for hourly employer cancellations (owner-approved design).

The worker clocked in but the employer refused to confirm attendance. Only an explicit,
authorized, independently checked finding may establish the trusted arrival that the
D-16-O guarantee needs. Negative findings change no money. Qualifying findings protect
max(earned, 50% guarantee) once, with the maker and checker kept separate.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any, Literal

import pytest
from app.core.errors import Conflict, Forbidden
from app.core.uow import UnitOfWork
from app.db.models.identity import AdminUser
from app.db.models.payments import ExternalPaymentRecord
from app.db.models.work import HourlyAttendanceFinding, HourlySession
from app.modules.payments import cancellation as pay_cancellation
from app.modules.payments.cancellation import _arrived
from app.modules.work import attendance, hourly_lifecycle
from sqlalchemy import select

from tests.integration.test_work_hourly_execution import START, _seed_hourly, _settings

pytestmark = pytest.mark.integration

CANCEL_AT = START + dt.timedelta(minutes=30)
ARRIVAL = START + dt.timedelta(minutes=2)


async def _admin(sessions: Any, role: str = "super_admin") -> uuid.UUID:
    actor = uuid.uuid4()
    async with UnitOfWork(sessions) as uow:
        uow.session.raw.add(
            AdminUser(
                id=actor,
                email=f"{actor}@example.test",
                full_name="Attendance Admin",
                role=role,
                password_hash="x" * 60,
                totp_enabled=True,
                review_identity_attested=True,
            )
        )
    return actor


async def _worker_clock_in_only(sessions: Any, session_id: uuid.UUID) -> uuid.UUID:
    """The worker clocks in; the employer never confirms. No trusted arrival exists."""
    async with UnitOfWork(sessions) as uow:
        row = await uow.session.raw.get_one(HourlySession, session_id)
        from app.db.models.jobs import BookingAssignment

        assignment = await uow.session.raw.get_one(BookingAssignment, row.assignment_id)
        worker = assignment.worker_id
    async with UnitOfWork(sessions) as uow:
        await hourly_lifecycle.clock_in(
            uow.session, session_id=session_id, actor_id=worker, now=ARRIVAL
        )
    return worker


async def _cancel_while_on_shift(sessions: Any, job_id: uuid.UUID, employer: uuid.UUID) -> None:
    async with UnitOfWork(sessions) as uow:
        await pay_cancellation.cancel_with_settlement(
            uow.session,
            job_id=job_id,
            actor=employer,
            worker_cancel=False,
            reason="employer cancels while the worker is on shift",
            now=CANCEL_AT,
            settings=_settings(),
        )


async def _records(sessions: Any, session_id: uuid.UUID) -> list[tuple[str, int]]:
    async with UnitOfWork(sessions) as uow:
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
    return sorted((r.kind, int(r.agreed_due_paise)) for r in rows)


async def _findings(sessions: Any, session_id: uuid.UUID) -> list[HourlyAttendanceFinding]:
    async with UnitOfWork(sessions) as uow:
        rows = (
            (
                await uow.session.execute(
                    select(HourlyAttendanceFinding).where(
                        HourlyAttendanceFinding.session_id == session_id
                    )
                )
            )
            .scalars()
            .all()
        )
    return list(rows)


async def _propose(
    sessions: Any,
    *,
    actor: uuid.UUID,
    session_id: uuid.UUID,
    determination: Literal["QUALIFYING_ARRIVAL", "NOT_ESTABLISHED"],
    arrival: dt.datetime | None,
    now: dt.datetime,
) -> str:
    async with UnitOfWork(sessions) as uow:
        result = await attendance.propose_finding(
            uow.session,
            actor=actor,
            session_id=session_id,
            determination=determination,
            qualifying_arrival_at=arrival,
            evidence_refs=["evidence:photo-0001", "evidence:dispute-note-7"],
            reason="Independent review of worker arrival evidence",
            dispute_id=None,
            now=now,
        )
    return str(result["approval_id"])


async def _decide(
    sessions: Any, *, actor: uuid.UUID, approval_id: str, accept: bool, now: dt.datetime
) -> dict[str, Any]:
    result: dict[str, Any] = {}
    async with UnitOfWork(sessions) as uow:
        result = await attendance.decide_finding(
            uow.session,
            actor=actor,
            approval_id=uuid.UUID(approval_id),
            accept=accept,
            now=now,
        )
    return result


async def test_negative_finding_changes_no_money_and_no_penalty(
    sessionmaker: Any, truncate_tables: None
) -> None:
    employer, _worker, job_id, session_id = await _seed_hourly(
        sessionmaker, payment_mode="RECORD_ONLY"
    )
    await _worker_clock_in_only(sessionmaker, session_id)
    await _cancel_while_on_shift(sessionmaker, job_id, employer)
    before = await _records(sessionmaker, session_id)

    maker, checker = await _admin(sessionmaker), await _admin(sessionmaker)
    approval = await _propose(
        sessionmaker,
        actor=maker,
        session_id=session_id,
        determination="NOT_ESTABLISHED",
        arrival=None,
        now=CANCEL_AT + dt.timedelta(minutes=5),
    )
    result = await _decide(
        sessionmaker,
        actor=checker,
        approval_id=approval,
        accept=True,
        now=CANCEL_AT + dt.timedelta(minutes=6),
    )

    assert result["money_effect"] == "none_negative"
    assert await _records(sessionmaker, session_id) == before  # no new obligation
    (finding,) = await _findings(sessionmaker, session_id)
    assert finding.determination == "NOT_ESTABLISHED"
    assert finding.maker_admin_id == maker and finding.checker_admin_id == checker
    assert finding.maker_admin_id != finding.checker_admin_id


async def test_qualifying_finding_protects_guarantee_once_for_record_only(
    sessionmaker: Any, truncate_tables: None
) -> None:
    employer, _worker, job_id, session_id = await _seed_hourly(
        sessionmaker, payment_mode="RECORD_ONLY"
    )
    await _worker_clock_in_only(sessionmaker, session_id)
    await _cancel_while_on_shift(sessionmaker, job_id, employer)
    # Without a trusted arrival the cancellation carries only its existing late-cancel
    # compensation (25% of the 40 000 base), not the 50% guarantee.
    before = await _records(sessionmaker, session_id)
    assert sum(amount for _kind, amount in before) == 10_000

    maker, checker = await _admin(sessionmaker), await _admin(sessionmaker)
    approval = await _propose(
        sessionmaker,
        actor=maker,
        session_id=session_id,
        determination="QUALIFYING_ARRIVAL",
        arrival=ARRIVAL,
        now=CANCEL_AT + dt.timedelta(minutes=5),
    )
    result = await _decide(
        sessionmaker,
        actor=checker,
        approval_id=approval,
        accept=True,
        now=CANCEL_AT + dt.timedelta(minutes=6),
    )
    assert result["money_effect"] == "record_only_topup"

    records = await _records(sessionmaker, session_id)
    # Protected = max(earned, 50% guarantee) = 20 000. The 10 000 late-cancel compensation is
    # kept and the excess is carried as a supplement, so nothing is duplicated.
    assert sum(amount for _kind, amount in records) == 20_000
    assert [kind for kind, _ in records] == ["cancellation_supplement", "primary"]
    assert len({kind for kind, _ in records}) == len(records)

    # Replaying the same finding is refused, and the obligation does not grow.
    with pytest.raises(Conflict):
        await _propose(
            sessionmaker,
            actor=maker,
            session_id=session_id,
            determination="QUALIFYING_ARRIVAL",
            arrival=ARRIVAL,
            now=CANCEL_AT + dt.timedelta(minutes=7),
        )
    assert await _records(sessionmaker, session_id) == records


async def test_qualifying_finding_satisfies_the_arrival_gate(
    sessionmaker: Any, truncate_tables: None
) -> None:
    employer, _worker, job_id, session_id = await _seed_hourly(
        sessionmaker, payment_mode="RECORD_ONLY"
    )
    await _worker_clock_in_only(sessionmaker, session_id)
    await _cancel_while_on_shift(sessionmaker, job_id, employer)
    maker, checker = await _admin(sessionmaker), await _admin(sessionmaker)
    approval = await _propose(
        sessionmaker,
        actor=maker,
        session_id=session_id,
        determination="QUALIFYING_ARRIVAL",
        arrival=ARRIVAL,
        now=CANCEL_AT + dt.timedelta(minutes=5),
    )
    await _decide(
        sessionmaker,
        actor=checker,
        approval_id=approval,
        accept=True,
        now=CANCEL_AT + dt.timedelta(minutes=6),
    )
    async with UnitOfWork(sessionmaker) as uow:
        hourly = await uow.session.raw.get_one(HourlySession, session_id)
        assert await _arrived(uow.session, hourly, CANCEL_AT + dt.timedelta(minutes=7))


async def test_maker_cannot_check_own_proposal(sessionmaker: Any, truncate_tables: None) -> None:
    employer, _worker, job_id, session_id = await _seed_hourly(
        sessionmaker, payment_mode="RECORD_ONLY"
    )
    await _worker_clock_in_only(sessionmaker, session_id)
    await _cancel_while_on_shift(sessionmaker, job_id, employer)
    maker = await _admin(sessionmaker)
    approval = await _propose(
        sessionmaker,
        actor=maker,
        session_id=session_id,
        determination="NOT_ESTABLISHED",
        arrival=None,
        now=CANCEL_AT + dt.timedelta(minutes=5),
    )
    with pytest.raises(Forbidden):
        await _decide(
            sessionmaker,
            actor=maker,
            approval_id=approval,
            accept=True,
            now=CANCEL_AT + dt.timedelta(minutes=6),
        )
    assert await _findings(sessionmaker, session_id) == []


async def test_non_super_admin_cannot_check(sessionmaker: Any, truncate_tables: None) -> None:
    employer, _worker, job_id, session_id = await _seed_hourly(
        sessionmaker, payment_mode="RECORD_ONLY"
    )
    await _worker_clock_in_only(sessionmaker, session_id)
    await _cancel_while_on_shift(sessionmaker, job_id, employer)
    maker = await _admin(sessionmaker)
    moderator = await _admin(sessionmaker, role="moderator")
    approval = await _propose(
        sessionmaker,
        actor=maker,
        session_id=session_id,
        determination="NOT_ESTABLISHED",
        arrival=None,
        now=CANCEL_AT + dt.timedelta(minutes=5),
    )
    with pytest.raises(Forbidden):
        await _decide(
            sessionmaker,
            actor=moderator,
            approval_id=approval,
            accept=True,
            now=CANCEL_AT + dt.timedelta(minutes=6),
        )


async def test_arrival_after_cancellation_is_refused(
    sessionmaker: Any, truncate_tables: None
) -> None:
    employer, _worker, job_id, session_id = await _seed_hourly(
        sessionmaker, payment_mode="RECORD_ONLY"
    )
    await _worker_clock_in_only(sessionmaker, session_id)
    await _cancel_while_on_shift(sessionmaker, job_id, employer)
    maker = await _admin(sessionmaker)
    with pytest.raises(Conflict):
        await _propose(
            sessionmaker,
            actor=maker,
            session_id=session_id,
            determination="QUALIFYING_ARRIVAL",
            arrival=CANCEL_AT + dt.timedelta(minutes=1),
            now=CANCEL_AT + dt.timedelta(minutes=5),
        )


async def test_stale_proposal_is_refused_after_material_change(
    sessionmaker: Any, truncate_tables: None
) -> None:
    employer, _worker, job_id, session_id = await _seed_hourly(
        sessionmaker, payment_mode="RECORD_ONLY"
    )
    await _worker_clock_in_only(sessionmaker, session_id)
    await _cancel_while_on_shift(sessionmaker, job_id, employer)
    maker, checker = await _admin(sessionmaker), await _admin(sessionmaker)
    approval = await _propose(
        sessionmaker,
        actor=maker,
        session_id=session_id,
        determination="QUALIFYING_ARRIVAL",
        arrival=ARRIVAL,
        now=CANCEL_AT + dt.timedelta(minutes=5),
    )
    # A material fact moves after the proposal (here, the session's payment state).
    async with UnitOfWork(sessionmaker) as uow:
        hourly = await uow.session.raw.get_one(HourlySession, session_id)
        hourly.payable_minutes = (hourly.payable_minutes or 0) + 1
    with pytest.raises(Conflict):
        await _decide(
            sessionmaker,
            actor=checker,
            approval_id=approval,
            accept=True,
            now=CANCEL_AT + dt.timedelta(minutes=6),
        )
    assert await _findings(sessionmaker, session_id) == []


async def test_rejected_proposal_does_not_block_a_fresh_one(
    sessionmaker: Any, truncate_tables: None
) -> None:
    employer, _worker, job_id, session_id = await _seed_hourly(
        sessionmaker, payment_mode="RECORD_ONLY"
    )
    await _worker_clock_in_only(sessionmaker, session_id)
    await _cancel_while_on_shift(sessionmaker, job_id, employer)
    maker, checker = await _admin(sessionmaker), await _admin(sessionmaker)
    first = await _propose(
        sessionmaker,
        actor=maker,
        session_id=session_id,
        determination="QUALIFYING_ARRIVAL",
        arrival=ARRIVAL,
        now=CANCEL_AT + dt.timedelta(minutes=5),
    )
    rejected = await _decide(
        sessionmaker,
        actor=checker,
        approval_id=first,
        accept=False,
        now=CANCEL_AT + dt.timedelta(minutes=6),
    )
    assert rejected["state"] == "rejected"
    second = await _propose(
        sessionmaker,
        actor=maker,
        session_id=session_id,
        determination="QUALIFYING_ARRIVAL",
        arrival=ARRIVAL,
        now=CANCEL_AT + dt.timedelta(minutes=7),
    )
    assert second != first
    assert await _findings(sessionmaker, session_id) == []
