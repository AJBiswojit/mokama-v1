"""Prompt 19 §1A row 17: a finding's dispute_id must belong to the same hourly session.

A dispute raised on another session, or a dispute id that does not exist, must be refused with
Conflict(dispute_not_for_session), and no finding or approval may be written.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

import pytest
from app.core.errors import Conflict
from app.core.uow import UnitOfWork
from app.db.models.work import HourlyAttendanceFinding
from app.modules.work import attendance
from sqlalchemy import select

from tests.integration.test_disputes import _raise
from tests.integration.test_work_attendance_gap_closure import _cancelled
from tests.integration.test_work_hourly_attendance_finding import (
    ARRIVAL,
    CANCEL_AT,
    _admin,
)

pytestmark = pytest.mark.integration


class _FixedClock:
    def __init__(self, at: dt.datetime) -> None:
        self._at = at

    def now(self) -> dt.datetime:
        return self._at


async def _propose_with_dispute(
    sessions: Any, *, actor: uuid.UUID, session_id: uuid.UUID, dispute_id: uuid.UUID
) -> None:
    async with UnitOfWork(sessions) as uow:
        await attendance.propose_finding(
            uow.session,
            actor=actor,
            session_id=session_id,
            determination="QUALIFYING_ARRIVAL",
            qualifying_arrival_at=ARRIVAL,
            evidence_refs=["evidence:photo-0001", "evidence:dispute-note-7"],
            reason="Independent review of worker arrival evidence",
            dispute_id=dispute_id,
            now=CANCEL_AT + dt.timedelta(minutes=30),
        )


async def _finding_count(sessions: Any, session_id: uuid.UUID) -> int:
    async with UnitOfWork(sessions) as uow:
        rows = (
            (
                await uow.session.raw.execute(
                    select(HourlyAttendanceFinding).where(
                        HourlyAttendanceFinding.session_id == session_id
                    )
                )
            )
            .scalars()
            .all()
        )
    return len(rows)


async def test_dispute_from_another_session_is_refused_without_writes(
    sessionmaker: Any, truncate_tables: None
) -> None:
    _employer_a, worker_a, _job_a, session_a = await _cancelled(sessionmaker)
    _employer_b, _worker_b, _job_b, session_b = await _cancelled(sessionmaker)
    assert session_a != session_b
    raised = await _raise(
        sessionmaker,
        # The RECORD_ONLY raise window is anchored to the database created_at (real time),
        # so the raise instant must clear the 72-hour window relative to real now.
        _FixedClock(dt.datetime.now(dt.UTC) + dt.timedelta(hours=73)),
        actor=worker_a,
        unit_type="session",
        unit_id=session_a,
    )
    dispute_on_a = uuid.UUID(raised["id"])
    maker = await _admin(sessionmaker)

    with pytest.raises(Conflict) as info:
        await _propose_with_dispute(
            sessionmaker, actor=maker, session_id=session_b, dispute_id=dispute_on_a
        )
    assert info.value.details["reason"] == "dispute_not_for_session"
    assert await _finding_count(sessionmaker, session_b) == 0


async def test_nonexistent_dispute_is_refused_without_writes(
    sessionmaker: Any, truncate_tables: None
) -> None:
    _employer, _worker, _job, session_id = await _cancelled(sessionmaker)
    maker = await _admin(sessionmaker)
    with pytest.raises(Conflict) as info:
        await _propose_with_dispute(
            sessionmaker, actor=maker, session_id=session_id, dispute_id=uuid.uuid4()
        )
    assert info.value.details["reason"] == "dispute_not_for_session"
    assert await _finding_count(sessionmaker, session_id) == 0
