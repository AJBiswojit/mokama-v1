"""Attendance approval provenance: an executed approval authorizes only its own determination.

The service derives a finding only from the approved payload. This module proves the database also
refuses a row that cites an executed approval but records a different material determination or
different material facts, even when the runtime role performs the insert.
"""

from __future__ import annotations

import datetime as dt
import json
import uuid
from typing import Any

import pytest
from app.core.uow import UnitOfWork
from app.db.models.work import HourlyAttendanceFinding
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from tests.integration.test_work_hourly_attendance_finding import (
    _admin,
    _cancel_while_on_shift,
    _decide,
    _propose,
    _worker_clock_in_only,
)
from tests.integration.test_work_hourly_execution import START, _seed_hourly

pytestmark = pytest.mark.integration

CANCEL_AT = START + dt.timedelta(minutes=30)
ARRIVAL = START + dt.timedelta(minutes=2)


async def _executed_not_established(sessionmaker: Any) -> tuple[uuid.UUID, str]:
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
        determination="NOT_ESTABLISHED",
        arrival=None,
        now=CANCEL_AT + dt.timedelta(minutes=5),
    )
    await _decide(
        sessionmaker,
        actor=checker,
        approval_id=approval,
        accept=True,
        now=CANCEL_AT + dt.timedelta(minutes=6),
    )
    return session_id, approval


_INSERT = text(
    "INSERT INTO hourly_attendance_findings (id, session_id, assignment_id, dispute_id, "
    "approval_id, determination, qualifying_arrival_at, evidence_refs, evidence_digest, "
    "material_digest, reason, policy_provenance, money_effect, maker_admin_id, checker_admin_id, "
    "idempotency_key, decided_at, executed_at) VALUES ("
    "CAST(:id AS uuid), CAST(:session_id AS uuid), CAST(:assignment_id AS uuid), "
    "CAST(:dispute_id AS uuid), CAST(:approval_id AS uuid), :determination, "
    ":qualifying_arrival_at, CAST(:evidence_refs AS jsonb), :evidence_digest, :material_digest, "
    ":reason, CAST(:policy_provenance AS jsonb), :money_effect, CAST(:maker_admin_id AS uuid), "
    "CAST(:checker_admin_id AS uuid), :idempotency_key, :decided_at, :executed_at)"
)


async def _forged_copy(sessionmaker: Any, session_id: uuid.UUID, **overrides: Any) -> None:
    """Insert a finding row cloned from the executed one with some material fields changed."""
    async with UnitOfWork(sessionmaker) as uow:
        row = (
            await uow.session.raw.execute(
                select(HourlyAttendanceFinding).where(
                    HourlyAttendanceFinding.session_id == session_id
                )
            )
        ).scalar_one()
        values: dict[str, Any] = {
            "id": str(uuid.uuid4()),
            "session_id": str(row.session_id),
            "assignment_id": str(row.assignment_id),
            "dispute_id": str(row.dispute_id) if row.dispute_id else None,
            "approval_id": str(row.approval_id),
            "determination": row.determination,
            "qualifying_arrival_at": row.qualifying_arrival_at,
            "evidence_refs": json.dumps(row.evidence_refs),
            "evidence_digest": row.evidence_digest,
            "material_digest": row.material_digest,
            "reason": row.reason,
            "policy_provenance": json.dumps(row.policy_provenance),
            "money_effect": row.money_effect,
            "maker_admin_id": str(row.maker_admin_id),
            "checker_admin_id": str(row.checker_admin_id),
            "idempotency_key": f"forged-{uuid.uuid4()}",
            "decided_at": row.decided_at,
            "executed_at": row.executed_at,
        }
        values.update(overrides)
        await uow.session.raw.execute(_INSERT, values)


async def _count(sessionmaker: Any, session_id: uuid.UUID) -> int:
    async with UnitOfWork(sessionmaker) as uow:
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


async def test_executed_not_established_approval_cannot_authorize_qualifying_arrival(
    sessionmaker: Any, truncate_tables: None
) -> None:
    session_id, _approval = await _executed_not_established(sessionmaker)
    assert await _count(sessionmaker, session_id) == 1  # the genuine service-path finding

    with pytest.raises(DBAPIError) as info:
        await _forged_copy(
            sessionmaker,
            session_id,
            determination="QUALIFYING_ARRIVAL",
            qualifying_arrival_at=ARRIVAL,
        )
    assert "not an executed independent approval" in str(info.value.orig)
    assert await _count(sessionmaker, session_id) == 1


async def test_executed_approval_cannot_authorize_different_arrival_or_material_facts(
    sessionmaker: Any, truncate_tables: None
) -> None:
    session_id, _approval = await _executed_not_established(sessionmaker)
    for overrides in (
        {"qualifying_arrival_at": ARRIVAL},
        {"evidence_digest": "f" * 64},
        {"material_digest": "e" * 64},
    ):
        with pytest.raises(DBAPIError) as info:
            await _forged_copy(sessionmaker, session_id, **overrides)
        assert "not an executed independent approval" in str(info.value.orig), overrides
    assert await _count(sessionmaker, session_id) == 1
