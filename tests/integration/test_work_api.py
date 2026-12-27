"""Prompt 15 HTTP surface: authenticated daily-work endpoints over real ASGI.

Drives the real app with real tokens against a funded ESCROW booking; the
frozen clock is shared with the app lifespan so arrival/finish windows are
exercised exactly as in production scheduling.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

import pytest
from app.core.uow import UnitOfWork
from app.db.models.identity import AuthSession
from app.db.models.work import WorkDay
from app.main import create_app
from app.modules.work import handlers as work_handlers

from tests.integration.jobs_support import app_settings, client_for, headers
from tests.integration.test_escrow_lifecycle import settings_for
from tests.integration.test_work_daily import _funded, _run_handler

pytestmark = pytest.mark.integration


async def _extend_sessions(sessions: Any, ids: dict[str, Any]) -> None:
    """Auth sessions in fixtures live one day; workdays run past that edge."""
    horizon = dt.datetime(2026, 12, 25, tzinfo=dt.UTC)
    async with UnitOfWork(sessions) as uow:
        for key in ("worker_session", "employer_session"):
            session = await uow.session.raw.get_one(AuthSession, ids[key])
            session.expires_at = horizon


async def _day_times(sessions: Any, day_id: uuid.UUID) -> tuple[Any, Any]:
    async with UnitOfWork(sessions) as uow:
        day = await uow.session.raw.get_one(WorkDay, day_id)
        times = (day.scheduled_start_at, day.scheduled_end_at)
    return times


def _hdr(settings: Any, clock: Any, ids: dict[str, Any], role: str) -> dict[str, str]:
    session_key = "worker_session" if role == "worker" else "employer_session"
    user_key = "worker" if role == "worker" else "employer"
    return headers(settings, ids[user_key], ids[session_key], clock)


async def test_work_endpoints_arrive_confirm_finish_proposal_approve(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any, tmp_path: Any
) -> None:
    settings_for(test_settings, tmp_path)  # payment settings parity with escrow suite
    ids = await _funded(sessionmaker, settings_for(test_settings, tmp_path), frozen_clock)
    await _extend_sessions(sessionmaker, ids)
    day_id = ids["days"][0]
    start_at, end_at = await _day_times(sessionmaker, day_id)
    settings = app_settings(test_settings)
    app = create_app(settings, clock=frozen_clock)
    async with app.router.lifespan_context(app), client_for(app) as client:
        # Arrival 30 minutes before start, as the worker.
        frozen_clock.set(start_at - dt.timedelta(minutes=30))
        arrived = await client.post(
            f"/api/v1/work-days/{day_id}/arrive",
            json={},
            headers={
                **_hdr(settings, frozen_clock, ids, "worker"),
                "Idempotency-Key": "work-api-arrive-0001",
            },
        )
        assert arrived.status_code == 200, arrived.text
        assert arrived.json()["status"] == "WORKER_ARRIVED"
        assert arrived.headers["cache-control"] == "no-store"
        # Idempotent replay returns the stored response, not a second arrival.
        replay = await client.post(
            f"/api/v1/work-days/{day_id}/arrive",
            json={},
            headers={
                **_hdr(settings, frozen_clock, ids, "worker"),
                "Idempotency-Key": "work-api-arrive-0001",
            },
        )
        assert replay.status_code == 200 and replay.json() == arrived.json()
        # The employer cannot arrive on the worker's behalf (role fast-fail).
        wrong_role = await client.post(
            f"/api/v1/work-days/{day_id}/arrive",
            json={},
            headers={
                **_hdr(settings, frozen_clock, ids, "employer"),
                "Idempotency-Key": "work-api-arrive-0002",
            },
        )
        assert wrong_role.status_code == 403, wrong_role.text

        # Employer confirms; both parties can read the day.
        frozen_clock.set(start_at)
        confirmed = await client.post(
            f"/api/v1/work-days/{day_id}/confirm-arrival",
            json={},
            headers={
                **_hdr(settings, frozen_clock, ids, "employer"),
                "Idempotency-Key": "work-api-confirm-0001",
            },
        )
        assert confirmed.status_code == 200, confirmed.text
        assert confirmed.json()["status"] == "ARRIVAL_CONFIRMED"
        fetched = await client.get(
            f"/api/v1/work-days/{day_id}",
            headers=_hdr(settings, frozen_clock, ids, "worker"),
        )
        assert fetched.status_code == 200, fetched.text
        assert fetched.json()["status"] == "ARRIVAL_CONFIRMED"
        assert fetched.headers["cache-control"] == "no-store"

        # Worker finishes at the scheduled end; employer proposes a bonus and
        # the worker accepts it; approval then releases base + bonus top-up.
        frozen_clock.set(end_at)
        finished = await client.post(
            f"/api/v1/work-days/{day_id}/finish",
            json={},
            headers={
                **_hdr(settings, frozen_clock, ids, "worker"),
                "Idempotency-Key": "work-api-finish-0001",
            },
        )
        assert finished.status_code == 200, finished.text
        assert finished.json()["status"] == "WORK_FINISHED"
        proposed = await client.post(
            f"/api/v1/work-days/{day_id}/wage-proposals",
            json={"kind": "bonus", "amount_paise": 5000},
            headers={
                **_hdr(settings, frozen_clock, ids, "employer"),
                "Idempotency-Key": "work-api-proposal-0001",
            },
        )
        assert proposed.status_code == 201, proposed.text
        proposal_id = proposed.json()["id"]
        accepted = await client.post(
            f"/api/v1/wage-proposals/{proposal_id}/accept",
            json={},
            headers={
                **_hdr(settings, frozen_clock, ids, "worker"),
                "Idempotency-Key": "work-api-accept-0001",
            },
        )
        assert accepted.status_code == 200, accepted.text
        approved = await client.post(
            f"/api/v1/work-days/{day_id}/approve",
            json={"bonus_paise": 0},
            headers={
                **_hdr(settings, frozen_clock, ids, "employer"),
                "Idempotency-Key": "work-api-approve-0001",
            },
        )
        assert approved.status_code == 200, approved.text
        assert approved.json()["status"] == "APPROVED"
        assert approved.json()["due_paise"] == 65000


async def test_work_endpoints_mark_absent_and_report_no_show(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any, tmp_path: Any
) -> None:
    ids = await _funded(sessionmaker, settings_for(test_settings, tmp_path), frozen_clock, days=2)
    await _extend_sessions(sessionmaker, ids)
    settings = app_settings(test_settings)
    app = create_app(settings, clock=frozen_clock)
    async with app.router.lifespan_context(app), client_for(app) as client:
        day1_start, _ = await _day_times(sessionmaker, ids["days"][0])
        day2_start, _ = await _day_times(sessionmaker, ids["days"][1])

        # Early no-show report is evidence only: the day stays SCHEDULED.
        frozen_clock.set(day1_start + dt.timedelta(hours=1))
        reported = await client.post(
            f"/api/v1/work-days/{ids['days'][0]}/report-no-show",
            json={},
            headers={
                **_hdr(settings, frozen_clock, ids, "employer"),
                "Idempotency-Key": "work-api-report-0001",
            },
        )
        assert reported.status_code == 200, reported.text
        async with UnitOfWork(sessionmaker) as uow:
            day1 = await uow.session.raw.get_one(WorkDay, ids["days"][0])
            assert day1.status == "SCHEDULED"

        # Day 2: employer marks the worker absent (advance notice recorded).
        frozen_clock.set(day2_start - dt.timedelta(hours=2))
        absent = await client.post(
            f"/api/v1/work-days/{ids['days'][1]}/mark-absent",
            json={},
            headers={
                **_hdr(settings, frozen_clock, ids, "employer"),
                "Idempotency-Key": "work-api-absent-0001",
            },
        )
        assert absent.status_code == 200, absent.text
        assert absent.json()["status"] == "ABSENT"


async def test_work_endpoint_no_show_decision_cancel(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any, tmp_path: Any
) -> None:
    ids = await _funded(sessionmaker, settings_for(test_settings, tmp_path), frozen_clock)
    await _extend_sessions(sessionmaker, ids)
    day_id = ids["days"][0]
    start_at, _ = await _day_times(sessionmaker, day_id)
    frozen_clock.set(start_at + dt.timedelta(hours=4))
    result = await _run_handler(
        sessionmaker, frozen_clock, work_handlers.no_show_declare, "NO_SHOW_DECLARE", day_id
    )
    assert result.result == {"status": "NO_SHOW"}

    settings = app_settings(test_settings)
    app = create_app(settings, clock=frozen_clock)
    async with app.router.lifespan_context(app), client_for(app) as client:
        decided = await client.post(
            f"/api/v1/jobs/{ids['job']}/no-show/decision",
            json={"decision": "cancel"},
            headers={
                **_hdr(settings, frozen_clock, ids, "employer"),
                "Idempotency-Key": "work-api-decision-0001",
            },
        )
        assert decided.status_code == 200, decided.text
        assert decided.json()["decision"] == "cancel"
        assert decided.json()["job_status"] == "CANCELLED"
        fetched = await client.get(
            f"/api/v1/work-days/{day_id}",
            headers=_hdr(settings, frozen_clock, ids, "worker"),
        )
        assert fetched.status_code == 200 and fetched.json()["status"] == "NO_SHOW"


async def test_work_endpoint_mutual_early_finish(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any, tmp_path: Any
) -> None:
    settings_for(test_settings, tmp_path)
    ids = await _funded(sessionmaker, settings_for(test_settings, tmp_path), frozen_clock)
    await _extend_sessions(sessionmaker, ids)
    day_id = ids["days"][0]
    start_at, end_at = await _day_times(sessionmaker, day_id)
    settings = app_settings(test_settings)
    app = create_app(settings, clock=frozen_clock)
    async with app.router.lifespan_context(app), client_for(app) as client:
        frozen_clock.set(start_at - dt.timedelta(minutes=30))
        arrived = await client.post(
            f"/api/v1/work-days/{day_id}/arrive",
            json={},
            headers={
                **_hdr(settings, frozen_clock, ids, "worker"),
                "Idempotency-Key": "work-api-ef-arrive-0001",
            },
        )
        assert arrived.status_code == 200, arrived.text
        frozen_clock.set(start_at)
        confirmed = await client.post(
            f"/api/v1/work-days/{day_id}/confirm-arrival",
            json={},
            headers={
                **_hdr(settings, frozen_clock, ids, "employer"),
                "Idempotency-Key": "work-api-ef-confirm-0001",
            },
        )
        assert confirmed.status_code == 200, confirmed.text

        # Inside the finish window the unilateral tap refuses (409).
        frozen_clock.set(end_at - dt.timedelta(minutes=30))
        early_tap = await client.post(
            f"/api/v1/work-days/{day_id}/finish",
            json={},
            headers={
                **_hdr(settings, frozen_clock, ids, "worker"),
                "Idempotency-Key": "work-api-ef-tap-0001",
            },
        )
        assert early_tap.status_code == 409, early_tap.text

        # The worker requests mutual early finish; replay is idempotent.
        created = await client.post(
            f"/api/v1/work-days/{day_id}/early-finish-requests",
            json={},
            headers={
                **_hdr(settings, frozen_clock, ids, "worker"),
                "Idempotency-Key": "work-api-ef-request-0001",
            },
        )
        assert created.status_code == 201, created.text
        request_id = created.json()["id"]
        assert created.json()["status"] == "PENDING"
        replay = await client.post(
            f"/api/v1/work-days/{day_id}/early-finish-requests",
            json={},
            headers={
                **_hdr(settings, frozen_clock, ids, "worker"),
                "Idempotency-Key": "work-api-ef-request-0001",
            },
        )
        assert replay.status_code == 201 and replay.json() == created.json()

        # Both parties can discover the pending request on the day view.
        fetched = await client.get(
            f"/api/v1/work-days/{day_id}",
            headers=_hdr(settings, frozen_clock, ids, "employer"),
        )
        assert fetched.status_code == 200, fetched.text
        assert fetched.json()["status"] == "ARRIVAL_CONFIRMED"
        assert fetched.json()["early_finish_request"]["id"] == request_id
        assert fetched.json()["early_finish_request"]["status"] == "PENDING"

        # The employer accepts: the day finishes and review starts now.
        accepted = await client.post(
            f"/api/v1/early-finish-requests/{request_id}/accept",
            json={},
            headers={
                **_hdr(settings, frozen_clock, ids, "employer"),
                "Idempotency-Key": "work-api-ef-accept-0001",
            },
        )
        assert accepted.status_code == 200, accepted.text
        assert accepted.json()["status"] == "ACCEPTED"
        fetched = await client.get(
            f"/api/v1/work-days/{day_id}",
            headers=_hdr(settings, frozen_clock, ids, "worker"),
        )
        assert fetched.json()["status"] == "WORK_FINISHED"
        assert fetched.json()["early_finish_request"]["status"] == "ACCEPTED"
