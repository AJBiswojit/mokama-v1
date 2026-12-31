"""Attendance evidence mapping row 16: the authenticated lifecycle executed as ``mokama_app``.

The application is started with its database URL pointed at the restricted runtime role, so the
propose, approve and read paths execute through real ASGI requests under the same grants that
production uses. The owner connection is used only to create the cancelled fixture and to set the
throwaway runtime password. No database object is modified by hand.
"""

from __future__ import annotations

import datetime as dt
from typing import Any

import httpx
import pytest
from app.core.config import Settings
from app.db.models.work import HourlyAttendanceFinding
from app.main import create_app
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError

from tests.integration.test_honour_merge_gate import _runtime_engine
from tests.integration.test_work_attendance_http import (  # noqa: F401  (fixtures)
    SESSION_PREFIX,
    Env,
    FixedClock,
    _cancelled_session,
    _decide,
    _propose,
    _snapshot,
    http_settings,
)
from tests.integration.test_work_hourly_execution import START

pytestmark = pytest.mark.integration

CANCEL_AT = START + dt.timedelta(minutes=30)


async def test_row16_authenticated_propose_and_decide_execute_as_mokama_app(
    sessionmaker: Any,
    truncate_tables: None,
    test_database_url: str,
    http_settings: Settings,  # noqa: F811  (fixture imported by name above)
) -> None:
    from app.modules.reference.seed import run_seed

    await run_seed(sessionmaker)
    owner = Env(sessionmaker, http_settings, FixedClock(CANCEL_AT + dt.timedelta(minutes=5)))
    _employer, _worker, session_id = await _cancelled_session(sessionmaker)
    maker = await owner.admin()
    checker = await owner.admin()
    clock = owner.clock

    owner_engine, runtime_engine, _password = await _runtime_engine(test_database_url)
    try:
        runtime_url = runtime_engine.url.render_as_string(hide_password=False)
        app = create_app(
            http_settings.model_copy(update={"database_url": runtime_url}), clock=clock
        )
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app, client=("198.19.7.7", 101)),
                base_url="http://test",
            ) as client,
        ):
            # Confirm the application really is connected as the restricted role.
            async with runtime_engine.connect() as conn:
                assert await conn.scalar(text("SELECT current_user")) == "mokama_app"

            maker_h = await owner.headers(maker, recent_at=clock.now())
            checker_h = await owner.headers(checker, recent_at=clock.now())

            proposed = await _propose(client, maker_h, session_id)
            assert proposed.status_code == 200, proposed.text
            approval_id = proposed.json()["approval_id"]
            assert proposed.headers["cache-control"] == "no-store"

            # Pending proposals change no finding.
            assert (await _snapshot(sessionmaker, session_id))["findings"] == 0

            decided = await _decide(client, checker_h, approval_id, accept=True)
            assert decided.status_code == 200, decided.text

            read = await client.get(
                f"{SESSION_PREFIX}/{session_id}/attendance-findings", headers=maker_h
            )
            assert read.status_code == 200, read.text
            assert "evidence:photo-0001" not in read.text

        snapshot = await _snapshot(sessionmaker, session_id)
        assert snapshot["findings"] == 1

        # Negative mutation permissions for the same role: each denied statement runs in its own
        # transaction, so one failure cannot mask the other.
        for statement in (
            "UPDATE hourly_attendance_findings SET reason = 'tampered'",
            "DELETE FROM hourly_attendance_findings",
        ):
            with pytest.raises(DBAPIError) as info:
                async with runtime_engine.begin() as conn:
                    await conn.execute(text(statement))
            assert "42501" in str(info.value.orig) or "permission denied" in str(info.value.orig)
        async with runtime_engine.connect() as conn:
            count = await conn.scalar(
                select(func.count())
                .select_from(HourlyAttendanceFinding)
                .where(HourlyAttendanceFinding.session_id == session_id)
            )
        assert count == 1
    finally:
        await runtime_engine.dispose()
        await owner_engine.dispose()
