"""Prompt 16 HTTP surface: authenticated hourly endpoints over real ASGI.

The real app runs with real access tokens against a funded ESCROW hourly
session, so ownership, role rechecks, idempotency, suspension and
confidentiality behave exactly as in production routing.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any, cast

import pytest
from app.core.uow import UnitOfWork
from app.db.models.identity import AuthSession
from app.db.models.payments import EscrowTranche, ExternalPaymentRecord
from app.db.models.reference import Setting
from app.db.models.work import HourlySession
from app.main import create_app
from app.modules.reference.seed import run_seed
from sqlalchemy import select

from tests.integration.jobs_support import app_settings, client_for, headers
from tests.integration.requests_support import make_employer, make_worker, reference_data
from tests.integration.test_work_hourly_execution import START, _seed_hourly, _tranche_ops

pytestmark = pytest.mark.integration

HORIZON = dt.datetime(2027, 1, 30, tzinfo=dt.UTC)
_SETTINGS: dict[str, Any] = {}


async def _auth_session(sessionmaker: Any, user_id: uuid.UUID) -> uuid.UUID:
    async with UnitOfWork(sessionmaker) as uow:
        row = await uow.session.scalar(
            select(AuthSession.id)
            .where(AuthSession.user_id == user_id)
            .order_by(AuthSession.created_at.desc())
            .limit(1)
        )
        assert row is not None
        session = await uow.session.raw.get_one(AuthSession, row)
        session.expires_at = HORIZON
    return cast(uuid.UUID, row)


async def _fixture(sessionmaker: Any) -> dict[str, Any]:
    """Funded hourly ESCROW session plus two unrelated third-party accounts."""
    # Documented bootstrap step (FULL_GUIDE §seeding): every registry default
    # must exist in ``settings``. The in-process suites inject the registry
    # defaults directly, so this is the first place the real settings service
    # is exercised over HTTP.
    await run_seed(sessionmaker)
    # The reduction floor is an operator value: unseeded it is NULL, and every
    # reduction fails closed (§1). Configure the synthetic floor for this suite.
    async with UnitOfWork(sessionmaker) as uow:
        floor = await uow.session.scalar(
            select(Setting).where(Setting.key == "WAGE_FLOOR_PER_HOUR_PAISE")
        )
        assert floor is not None
        floor.value = 5_000
    employer, worker, job_id, session_id = await _seed_hourly(
        sessionmaker, payment_mode="ESCROW", fund=True
    )
    refs = await reference_data(sessionmaker)
    other_employer, other_employer_session = await make_employer(
        sessionmaker, now=START - dt.timedelta(days=1), refs=refs
    )
    other_worker, other_worker_session = await make_worker(
        sessionmaker, now=START - dt.timedelta(days=1), refs=refs
    )
    async with UnitOfWork(sessionmaker) as uow:
        for session_id_value in (other_employer_session, other_worker_session):
            row = await uow.session.raw.get_one(AuthSession, session_id_value)
            row.expires_at = HORIZON
    return {
        "employer": employer,
        "worker": worker,
        "job": job_id,
        "session": session_id,
        "employer_session": await _auth_session(sessionmaker, employer),
        "worker_session": await _auth_session(sessionmaker, worker),
        "other_employer": other_employer,
        "other_employer_session": other_employer_session,
        "other_worker": other_worker,
        "other_worker_session": other_worker_session,
    }


def _hdr(settings: Any, clock: Any, user_id: uuid.UUID, session_id: uuid.UUID) -> dict[str, str]:
    return {"Authorization": headers(settings, user_id, session_id, clock)["Authorization"]}


async def test_hourly_http_clock_lifecycle_with_idempotent_replay(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any
) -> None:
    ids = await _fixture(sessionmaker)
    settings = app_settings(test_settings)
    app = create_app(settings, clock=frozen_clock)
    session_id = ids["session"]

    def worker_hdr() -> dict[str, str]:
        # Tokens are issued at the current frozen instant: never pre-computed
        # before the clock moves, or they would be born expired.
        return _hdr(settings, frozen_clock, ids["worker"], ids["worker_session"])

    def employer_hdr() -> dict[str, str]:
        return _hdr(settings, frozen_clock, ids["employer"], ids["employer_session"])

    async with app.router.lifespan_context(app), client_for(app) as client:
        frozen_clock.set(START - dt.timedelta(minutes=20))
        on_the_way = await client.post(
            f"/api/v1/sessions/{session_id}/on-the-way",
            json={},
            headers={**worker_hdr(), "Idempotency-Key": "hourly-api-way-1"},
        )
        assert on_the_way.status_code == 200, on_the_way.text
        assert on_the_way.json()["status"] == "ON_THE_WAY"
        assert on_the_way.headers["cache-control"] == "no-store"

        frozen_clock.set(START)
        clock_in = await client.post(
            f"/api/v1/sessions/{session_id}/clock-in",
            json={},
            headers={**worker_hdr(), "Idempotency-Key": "hourly-api-in-1"},
        )
        assert clock_in.status_code == 200, clock_in.text
        assert clock_in.json()["status"] == "CLOCKED_IN"
        replay = await client.post(
            f"/api/v1/sessions/{session_id}/clock-in",
            json={},
            headers={**worker_hdr(), "Idempotency-Key": "hourly-api-in-1"},
        )
        assert replay.status_code == 200 and replay.json() == clock_in.json()
        # Same key, different canonical body (a different action) must conflict.
        conflict = await client.post(
            f"/api/v1/sessions/{session_id}/clock-out",
            json={},
            headers={**worker_hdr(), "Idempotency-Key": "hourly-api-in-1"},
        )
        assert conflict.status_code == 409

        confirmed = await client.post(
            f"/api/v1/sessions/{session_id}/confirm-clock-in",
            json={},
            headers={**employer_hdr(), "Idempotency-Key": "hourly-api-confirm-1"},
        )
        assert confirmed.status_code == 200, confirmed.text

        detail = await client.get(f"/api/v1/sessions/{session_id}", headers=worker_hdr())
        assert detail.status_code == 200
        body = detail.json()
        assert body["status"] == "CLOCKED_IN"
        assert body["id"] == str(session_id)
        # Confidentiality: no other party's identity or contact data leaks.
        assert "phone" not in detail.text and "worker_id" not in body

        frozen_clock.set(START + dt.timedelta(minutes=75))
        clock_out = await client.post(
            f"/api/v1/sessions/{session_id}/clock-out",
            json={},
            headers={**worker_hdr(), "Idempotency-Key": "hourly-api-out-1"},
        )
        assert clock_out.status_code == 200, clock_out.text
        assert clock_out.json()["status"] == "CLOCKED_OUT"
        assert clock_out.json()["worked_minutes"] == 75


async def test_hourly_http_role_and_ownership_denials(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any
) -> None:
    ids = await _fixture(sessionmaker)
    settings = app_settings(test_settings)
    app = create_app(settings, clock=frozen_clock)
    session_id = ids["session"]

    def worker_hdr() -> dict[str, str]:
        return _hdr(settings, frozen_clock, ids["worker"], ids["worker_session"])

    def employer_hdr() -> dict[str, str]:
        return _hdr(settings, frozen_clock, ids["employer"], ids["employer_session"])

    def other_worker_hdr() -> dict[str, str]:
        return _hdr(settings, frozen_clock, ids["other_worker"], ids["other_worker_session"])

    def other_employer_hdr() -> dict[str, str]:
        return _hdr(settings, frozen_clock, ids["other_employer"], ids["other_employer_session"])

    async with app.router.lifespan_context(app), client_for(app) as client:
        # A different worker cannot see or act on this session.
        assert (
            await client.get(f"/api/v1/sessions/{session_id}", headers=other_worker_hdr())
        ).status_code == 404
        assert (
            await client.post(
                f"/api/v1/sessions/{session_id}/clock-in",
                json={},
                headers={**other_worker_hdr(), "Idempotency-Key": "hourly-api-x-1"},
            )
        ).status_code in {403, 404}
        # A different employer cannot see it either.
        # Cross-employer reads hide existence exactly like a missing session.
        assert (
            await client.get(f"/api/v1/sessions/{session_id}", headers=other_employer_hdr())
        ).status_code == 404
        assert (
            await client.get(f"/api/v1/sessions/{uuid.uuid4()}", headers=worker_hdr())
        ).status_code == 404
        # The worker cannot confirm their own clock-in; the employer can.
        frozen_clock.set(START)
        await client.post(
            f"/api/v1/sessions/{session_id}/clock-in",
            json={},
            headers={**worker_hdr(), "Idempotency-Key": "hourly-api-in-2"},
        )
        self_confirm = await client.post(
            f"/api/v1/sessions/{session_id}/confirm-clock-in",
            json={},
            headers={**worker_hdr(), "Idempotency-Key": "hourly-api-sel-f-1"},
        )
        assert self_confirm.status_code in {403, 404}
        confirmed = await client.post(
            f"/api/v1/sessions/{session_id}/confirm-clock-in",
            json={},
            headers={**employer_hdr(), "Idempotency-Key": "hourly-api-confirm-2"},
        )
        assert confirmed.status_code == 200

        # The worker records the attendance, then the account is suspended. Global
        # auth policy rejects a suspended account's token outright (401), so the
        # suspension must never be the thing that erases the earned wage: the
        # employer's approval still settles the worker's money.
        frozen_clock.set(START + dt.timedelta(minutes=80))
        assert (
            await client.post(
                f"/api/v1/sessions/{session_id}/clock-out",
                json={},
                headers={**worker_hdr(), "Idempotency-Key": "hourly-api-out-2"},
            )
        ).status_code == 200
        async with UnitOfWork(sessionmaker) as uow:
            from app.db.models.identity import User

            user = await uow.session.raw.get_one(User, ids["worker"])
            user.status = "suspended"
        assert (
            await client.get(f"/api/v1/sessions/{session_id}", headers=worker_hdr())
        ).status_code == 401
        assert (
            await client.post(
                f"/api/v1/sessions/{session_id}/clock-in",
                json={},
                headers={**worker_hdr(), "Idempotency-Key": "hourly-api-susp-1"},
            )
        ).status_code == 401
        approved = await client.post(
            f"/api/v1/sessions/{session_id}/approve",
            json={},
            headers={**employer_hdr(), "Idempotency-Key": "hourly-api-appr-2"},
        )
        assert approved.status_code == 200, approved.text
        assert approved.json()["status"] == "APPROVED"
        # 80 min of unprotected-zone work at 10 000/h, ROUND_HALF_UP.
        assert approved.json()["final_amount_paise"] == 13_333
        releases = [r for r in await _tranche_ops(sessionmaker, session_id) if r.kind == "RELEASE"]
        assert sum(r.requested_amount_paise for r in releases) >= 13_333


async def test_hourly_http_proposals_additional_work_and_corrections(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any
) -> None:
    ids = await _fixture(sessionmaker)
    settings = app_settings(test_settings)
    app = create_app(settings, clock=frozen_clock)
    session_id = ids["session"]

    def worker_hdr() -> dict[str, str]:
        # Tokens are issued at the current frozen instant: never pre-computed
        # before the clock moves, or they would be born expired.
        return _hdr(settings, frozen_clock, ids["worker"], ids["worker_session"])

    def employer_hdr() -> dict[str, str]:
        return _hdr(settings, frozen_clock, ids["employer"], ids["employer_session"])

    async with app.router.lifespan_context(app), client_for(app) as client:
        frozen_clock.set(START)
        await client.post(
            f"/api/v1/sessions/{session_id}/clock-in",
            json={},
            headers={**worker_hdr(), "Idempotency-Key": "hourly-api-in-3"},
        )
        await client.post(
            f"/api/v1/sessions/{session_id}/confirm-clock-in",
            json={},
            headers={**employer_hdr(), "Idempotency-Key": "hourly-api-confirm-3"},
        )
        # Additional hours are authorized by the employer over HTTP.
        additional = await client.post(
            f"/api/v1/sessions/{session_id}/additional-work",
            json={"authorized_minutes": 30, "reason": "Extra stock counting agreed"},
            headers={**employer_hdr(), "Idempotency-Key": "hourly-api-add-1"},
        )
        assert additional.status_code == 201, additional.text
        assert additional.json()["authorized_minutes"] == 30
        worker_attempt = await client.post(
            f"/api/v1/sessions/{session_id}/additional-work",
            json={"authorized_minutes": 30, "reason": "Worker self-authorization"},
            headers={**worker_hdr(), "Idempotency-Key": "hourly-api-add-2"},
        )
        assert worker_attempt.status_code in {403, 404}

        # Worker attendance correction: reported once, never applied.
        correction = await client.post(
            f"/api/v1/sessions/{session_id}/attendance-corrections",
            json={
                "kind": "CLOCK_OUT",
                "reported_event_at": (START + dt.timedelta(minutes=60)).isoformat(),
            },
            headers={**worker_hdr(), "Idempotency-Key": "hourly-api-corr-1"},
        )
        assert correction.status_code == 201, correction.text
        assert correction.json()["status"] == "PENDING"
        duplicate = await client.post(
            f"/api/v1/sessions/{session_id}/attendance-corrections",
            json={
                "kind": "CLOCK_OUT",
                "reported_event_at": (START + dt.timedelta(minutes=61)).isoformat(),
            },
            headers={**worker_hdr(), "Idempotency-Key": "hourly-api-corr-2"},
        )
        assert duplicate.status_code == 409
        async with UnitOfWork(sessionmaker) as uow:
            hourly = await uow.session.raw.get_one(HourlySession, session_id)
            assert hourly.clock_out_at is None  # the report never rewrites time
            rows = (
                (
                    await uow.session.execute(
                        select(HourlySession)
                        .where(HourlySession.id == session_id)
                        .execution_options(populate_existing=True)
                    )
                )
                .scalars()
                .all()
            )
            assert rows[0].clock_out_at is None

        # A reduction proposal needs an accepted worker decision; the employer
        # cannot reduce unilaterally through the approval endpoint.
        frozen_clock.set(START + dt.timedelta(minutes=90))
        await client.post(
            f"/api/v1/sessions/{session_id}/clock-out",
            json={},
            headers={**worker_hdr(), "Idempotency-Key": "hourly-api-out-3"},
        )
        unilateral = await client.post(
            f"/api/v1/sessions/{session_id}/approve",
            json={"approved_minutes": 30},
            headers={**employer_hdr(), "Idempotency-Key": "hourly-api-approve-1"},
        )
        assert unilateral.status_code == 409
        assert unilateral.json()["error"]["details"]["reason"] == "unilateral_reduction_forbidden"

        # Only the employer may propose, and only the worker may accept; the
        # accepted reduction then authorizes the reduced approval.
        worker_proposal = await client.post(
            f"/api/v1/sessions/{session_id}/wage-proposals",
            json={
                "kind": "reduce",
                "proposed_minutes": 60,
                "amount_paise": 5_000,
                "reason": "Worker attempted self-reduction",
            },
            headers={**worker_hdr(), "Idempotency-Key": "hourly-api-prop-0"},
        )
        assert worker_proposal.status_code == 403
        proposal = await client.post(
            f"/api/v1/sessions/{session_id}/wage-proposals",
            json={
                "kind": "reduce",
                "proposed_minutes": 60,
                "amount_paise": 5_000,
                "reason": "Agreed sixty minutes",
            },
            headers={**employer_hdr(), "Idempotency-Key": "hourly-api-prop-1"},
        )
        assert proposal.status_code == 201, proposal.text
        proposal_id = proposal.json()["id"]
        employer_accept = await client.post(
            f"/api/v1/wage-proposals/{proposal_id}/accept",
            json={},
            headers={**employer_hdr(), "Idempotency-Key": "hourly-api-prop-2"},
        )
        assert employer_accept.status_code in {403, 409}
        accepted = await client.post(
            f"/api/v1/wage-proposals/{proposal_id}/accept",
            json={},
            headers={**worker_hdr(), "Idempotency-Key": "hourly-api-prop-3"},
        )
        assert accepted.status_code == 200, accepted.text
        reduced = await client.post(
            f"/api/v1/sessions/{session_id}/approve",
            json={"approved_minutes": 60},
            headers={**employer_hdr(), "Idempotency-Key": "hourly-api-approve-2"},
        )
        assert reduced.status_code == 200, reduced.text
        assert reduced.json()["approved_minutes"] == 60
        assert reduced.json()["final_amount_paise"] == 10_000


async def test_record_only_hourly_obligation_and_receipt_over_http(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any
) -> None:
    """§6 over authenticated routes: RECORD_ONLY obligation + confirmed receipt.

    No ESCROW order, tranche, capture or provider call exists at any point; the
    obligation is created by approval and settled only by the counterparty's
    confirmation.
    """
    await run_seed(sessionmaker)
    employer, worker, _job_id, session_id = await _seed_hourly(
        sessionmaker, payment_mode="RECORD_ONLY", fund=False
    )
    settings = app_settings(test_settings)
    app = create_app(settings, clock=frozen_clock)
    employer_session = await _auth_session(sessionmaker, employer)
    worker_session = await _auth_session(sessionmaker, worker)

    def employer_hdr() -> dict[str, str]:
        return _hdr(settings, frozen_clock, employer, employer_session)

    def worker_hdr() -> dict[str, str]:
        return _hdr(settings, frozen_clock, worker, worker_session)

    async with app.router.lifespan_context(app), client_for(app) as client:
        frozen_clock.set(START)
        clock_in = await client.post(
            f"/api/v1/sessions/{session_id}/clock-in",
            json={},
            headers={**worker_hdr(), "Idempotency-Key": "hourly-ro-clock-in-0001"},
        )
        assert clock_in.status_code == 200, clock_in.text
        assert (
            await client.post(
                f"/api/v1/sessions/{session_id}/confirm-clock-in",
                json={},
                headers={**employer_hdr(), "Idempotency-Key": "hourly-ro-confirm-0001"},
            )
        ).status_code == 200
        frozen_clock.set(START + dt.timedelta(minutes=90))
        assert (
            await client.post(
                f"/api/v1/sessions/{session_id}/clock-out",
                json={},
                headers={**worker_hdr(), "Idempotency-Key": "hourly-ro-clock-out-0001"},
            )
        ).status_code == 200
        approved = await client.post(
            f"/api/v1/sessions/{session_id}/approve",
            json={},
            headers={**employer_hdr(), "Idempotency-Key": "hourly-ro-approve-0001"},
        )
        assert approved.status_code == 200, approved.text
        assert approved.json()["payment_state"] == "DUE"
        assert approved.json()["final_amount_paise"] == 15_000

        declared = await client.post(
            f"/api/v1/sessions/{session_id}/external-payments",
            json={"amount_paise": 15_000, "method": "CASH", "masked_reference": "**cash"},
            headers={**employer_hdr(), "Idempotency-Key": "hourly-ro-declare-0001"},
        )
        assert declared.status_code == 201, declared.text
        declaration_id = declared.json()["id"]
        # The declarer cannot confirm their own receipt.
        assert (
            await client.post(
                f"/api/v1/external-payments/{declaration_id}/confirm",
                json={},
                headers={**employer_hdr(), "Idempotency-Key": "hourly-ro-self-confirm-01"},
            )
        ).status_code in {403, 409}
        confirmed = await client.post(
            f"/api/v1/external-payments/{declaration_id}/confirm",
            json={},
            headers={**worker_hdr(), "Idempotency-Key": "hourly-ro-receipt-confirm-1"},
        )
        assert confirmed.status_code == 200, confirmed.text
        detail = await client.get(f"/api/v1/sessions/{session_id}", headers=worker_hdr())
        assert detail.json()["status"] == "PAID"
        assert detail.json()["payment_state"] == "SETTLED"
        replay = await client.post(
            f"/api/v1/external-payments/{declaration_id}/confirm",
            json={},
            headers={**worker_hdr(), "Idempotency-Key": "hourly-ro-receipt-confirm-1"},
        )
        assert replay.status_code == 200  # idempotent replay of the same key

    async with UnitOfWork(sessionmaker) as uow:
        job = await uow.session.scalar(
            select(ExternalPaymentRecord).where(ExternalPaymentRecord.session_id == session_id)
        )
        assert job is not None
        assert job.state == "SETTLED" and job.confirmed_total_paise == 15_000
        assert job.balance_paise == 0
        tranches = (
            (
                await uow.session.execute(
                    select(EscrowTranche).where(EscrowTranche.session_id == session_id)
                )
            )
            .scalars()
            .all()
        )
    assert tranches == []
