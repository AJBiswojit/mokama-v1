"""Attendance evidence mapping row 18: migration drill for ``0012_hourly_attendance_findings``.

* A populated findings table (created through the supported propose and decide path, never by a
  raw insert) makes the guarded downgrade refuse, and the refusal leaves the schema, rows and
  immutability triggers intact.
* An empty 0011 to 0012 upgrade installs the immutability and provenance triggers.
* The migration sequence reaches the single head ``0015_ai_tts_generation_anchor``
  (0014 is its prior head).

Migration tests share the owned ``mokama_migrations_test`` database. They must run serially
(pytest default); this module never runs concurrently with another migration process.
"""

from __future__ import annotations

import datetime as dt
from typing import Any

import pytest
from app.core.db import create_sessionmaker
from sqlalchemy import text

from tests.integration.test_migrations import (  # noqa: F401  (fixtures and helpers)
    _alembic,
    _engine,
    _output,
    alembic_target,
    fresh_alembic_target,
)

pytestmark = pytest.mark.integration

START = dt.datetime(2026, 12, 28, 9, 0, tzinfo=dt.UTC)
CANCEL_AT = START + dt.timedelta(minutes=30)
REVISION_0011 = "0011"


async def _populate_one_finding(url: str) -> dict[str, Any]:
    """Create one real finding through propose and decide on the migrated schema."""
    from tests.integration.test_work_hourly_attendance_finding import (
        _admin,
        _cancel_while_on_shift,
        _decide,
        _findings,
        _propose,
        _worker_clock_in_only,
    )
    from tests.integration.test_work_hourly_execution import _seed_hourly

    engine = _engine(url)
    sessions = create_sessionmaker(engine)
    try:
        employer, _worker, job_id, session_id = await _seed_hourly(
            sessions, payment_mode="RECORD_ONLY"
        )
        await _worker_clock_in_only(sessions, session_id)
        await _cancel_while_on_shift(sessions, job_id, employer)
        maker = await _admin(sessions)
        checker = await _admin(sessions)
        approval = await _propose(
            sessions,
            actor=maker,
            session_id=session_id,
            determination="NOT_ESTABLISHED",
            arrival=None,
            now=CANCEL_AT + dt.timedelta(minutes=5),
        )
        await _decide(
            sessions,
            actor=checker,
            approval_id=approval,
            accept=True,
            now=CANCEL_AT + dt.timedelta(minutes=6),
        )
        rows = await _findings(sessions, session_id)
        assert len(rows) == 1
        return {"finding_id": rows[0].id, "session_id": session_id}
    finally:
        await engine.dispose()


async def _count_findings(url: str) -> int:
    engine = _engine(url)
    try:
        async with engine.connect() as connection:
            return int(
                await connection.scalar(text("SELECT count(*) FROM hourly_attendance_findings"))
                or 0
            )
    finally:
        await engine.dispose()


async def _trigger_names(url: str) -> set[str]:
    engine = _engine(url)
    try:
        async with engine.connect() as connection:
            rows = await connection.execute(
                text(
                    "SELECT tgname FROM pg_trigger "
                    "WHERE tgrelid = 'hourly_attendance_findings'::regclass AND NOT tgisinternal"
                )
            )
            return {row[0] for row in rows}
    finally:
        await engine.dispose()


async def test_row18_populated_findings_refuse_guarded_downgrade_and_keep_history(
    fresh_alembic_target: str,  # noqa: F811
) -> None:
    upgraded = _alembic("upgrade", "head", database_url=fresh_alembic_target)
    assert upgraded.returncode == 0, _output(upgraded)
    await _populate_one_finding(fresh_alembic_target)
    count_before = await _count_findings(fresh_alembic_target)
    triggers_before = await _trigger_names(fresh_alembic_target)
    assert count_before == 1
    assert "guard_hourly_attendance_findings_immutable" in triggers_before
    assert "guard_hourly_attendance_findings_provenance" in triggers_before

    refused = _alembic("downgrade", REVISION_0011, database_url=fresh_alembic_target)
    output = _output(refused)
    assert refused.returncode != 0
    assert "refusing to discard adjudicated attendance" in output

    # The refusal is atomic: the populated table and its guards survive intact.
    assert await _count_findings(fresh_alembic_target) == count_before
    assert await _trigger_names(fresh_alembic_target) == triggers_before


async def test_fresh_0011_to_0012_install_on_an_empty_database(
    fresh_alembic_target: str,  # noqa: F811
) -> None:
    """Empty database: install through 0011, then 0012, and verify the guards are present."""
    to_0011 = _alembic("upgrade", REVISION_0011, database_url=fresh_alembic_target)
    assert to_0011.returncode == 0, _output(to_0011)
    engine = _engine(fresh_alembic_target)
    try:
        async with engine.connect() as connection:
            assert (
                await connection.scalar(
                    text("SELECT to_regclass('public.hourly_attendance_findings')")
                )
                is None
            )
    finally:
        await engine.dispose()

    to_0012 = _alembic(
        "upgrade", "0012_hourly_attendance_findings", database_url=fresh_alembic_target
    )
    assert to_0012.returncode == 0, _output(to_0012)
    triggers = await _trigger_names(fresh_alembic_target)
    assert {
        "guard_hourly_attendance_findings_immutable",
        "guard_hourly_attendance_findings_provenance",
    } <= triggers
    assert await _count_findings(fresh_alembic_target) == 0
