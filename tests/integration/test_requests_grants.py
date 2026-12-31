"""Prompt 12 final merge gate: the restricted-runtime contract for requests.

Every database mutation below runs as the real ``mokama_app`` role over an
authenticated connection (never ``SET ROLE``), so what is exercised is the grant
set the application actually has — not the migration owner's.

Two properties are proven:

* **Offered terms are immutable.** An offer is the contract a worker accepts. No
  runtime role may rewrite its wage, dates, shift times, maximum payable hours,
  payment mode, offer version or the whole snapshot — and changing all three
  provenance columns together is not a way around it either.
* **Legitimate lifecycle writes still work.** Status transitions, response
  observations, deadlines and the reopen path keep writing as before.

The guard is one row's guard, mirroring the established
``guard_booking_assignment_terms()`` trigger; there is no second offer table.
"""

from __future__ import annotations

import datetime as dt
import json
import uuid
from typing import Any

import pytest
import sqlalchemy as sa
from app.core.clock import FrozenClock
from app.core.db import create_sessionmaker
from app.core.uow import UnitOfWork
from app.modules.jobs.schemas import JobCreate
from app.modules.jobs.service import JobService
from app.modules.jobs.service import Principal as JobPrincipal
from app.modules.reference.seed import run_seed
from app.modules.reference.settings_service import SettingsService
from app.modules.requests import repository as request_repository
from app.modules.requests.service import Principal, RequestConflict, RequestService
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

from tests.integration.jobs_support import job_body
from tests.integration.requests_support import make_employer, make_worker, reference_data
from tests.integration.test_honour_merge_gate import _runtime_engine

pytestmark = pytest.mark.integration

#: Every statement an application role must never be able to execute against a
#: captured offer. Each one is a distinct prohibited mutation the gate names.
PROHIBITED_OFFER_WRITES = {
    "offered_wage": (
        "UPDATE job_requests SET offer_snapshot = jsonb_set("
        "offer_snapshot, '{wage_per_day_paise}', '1'::jsonb) WHERE id = :r"
    ),
    "offered_dates": (
        "UPDATE job_requests SET offer_snapshot = jsonb_set("
        "offer_snapshot, '{start_date}', '\"2027-01-01\"'::jsonb) WHERE id = :r"
    ),
    "offered_shifts": (
        "UPDATE job_requests SET offer_snapshot = jsonb_set("
        "offer_snapshot, '{shift_slots}', '[]'::jsonb) WHERE id = :r"
    ),
    "offered_max_hours": (
        "UPDATE job_requests SET offer_snapshot = jsonb_set("
        "offer_snapshot, '{max_minutes}', '1'::jsonb) WHERE id = :r"
    ),
    "offered_payment_mode": "UPDATE job_requests SET payment_mode = 'ESCROW' WHERE id = :r",
    "offer_version": "UPDATE job_requests SET offer_version = 9 WHERE id = :r",
    "full_snapshot_replacement": (
        "UPDATE job_requests SET offer_snapshot = '{\"forged\": true}'::jsonb WHERE id = :r"
    ),
    # The bypass attempt: move all three provenance columns together.
    "all_provenance_together": (
        "UPDATE job_requests SET offer_snapshot = '{\"forged\": true}'::jsonb, "
        "payment_mode = 'ESCROW', offer_version = 7 WHERE id = :r"
    ),
    "delete_request": "DELETE FROM job_requests WHERE id = :r",
}


async def _runtime_offer(
    sessionmaker: Any, test_database_url: str
) -> tuple[Any, Any, uuid.UUID, uuid.UUID]:
    """Seed an employer/worker with the owner role, then offer via ``mokama_app``.

    The request itself is created by the restricted role so the row under attack
    is genuinely an application-written row.
    """
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    clock = FrozenClock(dt.datetime(2026, 12, 12, 6, 0, tzinfo=dt.UTC))
    employer, _ = await make_employer(sessionmaker, now=clock.now(), refs=refs)
    worker, _ = await make_worker(sessionmaker, now=clock.now(), refs=refs)

    owner_engine, _, _ = await _runtime_engine(test_database_url)
    try:
        password = await _runtime_password(owner_engine)
    finally:
        await owner_engine.dispose()
    runtime_engine = create_async_engine(
        sa.engine.make_url(test_database_url).set(username="mokama_app", password=password),
        poolclass=sa.pool.NullPool,
    )
    runtime_sessions = create_sessionmaker(runtime_engine)
    jobs = JobService(runtime_sessions, clock, SettingsService(runtime_sessions))
    async with UnitOfWork(runtime_sessions) as uow:
        created = await jobs.create(
            uow.session,
            principal=JobPrincipal(employer, uuid.uuid4()),
            # A three-day listing, so the offer really carries three shifts and a
            # rewritten ``shift_slots`` array is a meaningful attack.
            body=JobCreate.model_validate(
                job_body(refs, start_date="2026-12-20", end_date="2026-12-22")
            ),
        )
    job_id = uuid.UUID(created["job"]["id"])
    service = RequestService(
        runtime_sessions,
        clock,
        SettingsService(runtime_sessions),
        deployment_payment_mode="RECORD_ONLY",
    )
    async with UnitOfWork(runtime_sessions) as uow:
        sent = await service.create_request(
            uow.session,
            principal=Principal(employer, uuid.uuid4()),
            job_id=job_id,
            worker_user_id=worker,
        )
    return runtime_engine, runtime_sessions, job_id, uuid.UUID(sent["request"]["id"])


async def _runtime_password(owner_engine: Any) -> str:
    import secrets

    password = secrets.token_urlsafe(24)
    async with owner_engine.begin() as connection:
        command = await connection.scalar(
            text("SELECT format('ALTER ROLE mokama_app PASSWORD %L', CAST(:password AS text))"),
            {"password": password},
        )
        await connection.execute(text(command))
    return password


@pytest.mark.parametrize(("label", "statement"), sorted(PROHIBITED_OFFER_WRITES.items()))
async def test_offered_terms_are_immutable_for_the_runtime_role(
    sessionmaker: Any,
    truncate_tables: None,
    test_database_url: str,
    label: str,
    statement: str,
) -> None:
    """Each prohibited offer mutation is rejected by the database itself.

    The runtime role *has* ``UPDATE`` and ``DELETE`` on ``job_requests`` (Prompt 02
    grants them on every non-append table), so a ``permission denied`` answer would
    mean the grant set was the only protection. It is not: the row guard refuses
    the write, which is what makes the offer immutable rather than merely
    inconvenient to change.
    """
    runtime_engine, runtime_sessions, _job_id, request_id = await _runtime_offer(
        sessionmaker, test_database_url
    )
    try:
        with pytest.raises(DBAPIError) as raised:
            async with runtime_engine.begin() as connection:
                assert await connection.scalar(text("SELECT current_user")) == "mokama_app"
                await connection.execute(text(statement), {"r": request_id})
        message = str(raised.value).lower()
        assert "immutable" in message or "permanent" in message, message
        assert "permission denied" not in message, "the grant set cannot be the only guard"

        # The offer is byte-for-byte what the worker was shown.
        async with UnitOfWork(runtime_sessions) as uow:
            row = await request_repository.request(uow.session, request_id)
        assert row is not None
        assert row.payment_mode == "RECORD_ONLY"
        assert row.offer_version == 1
        assert row.offer_snapshot is not None
        assert row.offer_snapshot["wage_per_day_paise"] == 60000
        assert row.offer_snapshot["start_date"] == "2026-12-20"
        assert row.offer_snapshot["payment_mode"] == "RECORD_ONLY"
        assert len(row.offer_snapshot["shift_slots"]) == 3
    finally:
        await runtime_engine.dispose()


async def test_legitimate_request_lifecycle_writes_still_succeed(
    sessionmaker: Any, truncate_tables: None, test_database_url: str
) -> None:
    """The guard blocks only the contract; the lifecycle it exists for still runs.

    A rejection is driven end-to-end by the restricted role, which must still be
    able to write ``status``, ``responded_at``, ``response_seconds`` and
    ``updated_at``, and to reopen the listing afterwards.
    """
    runtime_engine, runtime_sessions, job_id, request_id = await _runtime_offer(
        sessionmaker, test_database_url
    )
    try:
        clock = FrozenClock(dt.datetime(2026, 12, 12, 6, 2, tzinfo=dt.UTC))
        service = RequestService(
            runtime_sessions,
            clock,
            SettingsService(runtime_sessions),
            deployment_payment_mode="RECORD_ONLY",
        )
        async with UnitOfWork(runtime_sessions) as uow:
            worker_id = await uow.session.scalar(
                text("SELECT worker_id FROM job_requests WHERE id = :r"), {"r": request_id}
            )
        async with UnitOfWork(runtime_sessions) as uow:
            await service.reject(
                uow.session,
                principal=Principal(worker_id, uuid.uuid4()),
                request_id=request_id,
            )
        async with UnitOfWork(runtime_sessions) as uow:
            row = await request_repository.request(uow.session, request_id)
            job = await uow.session.scalar(
                text("SELECT status FROM jobs WHERE id = :j"), {"j": job_id}
            )
        assert row is not None
        assert row.status == "REJECTED"
        assert row.responded_at is not None
        assert row.response_seconds is not None
        assert job == "OPEN"  # the reopen path wrote the jobs row and its timer
        # The offer is untouched by the transition.
        assert row.offer_snapshot is not None
        assert row.offer_snapshot["wage_per_day_paise"] == 60000
        assert row.payment_mode == "RECORD_ONLY"
    finally:
        await runtime_engine.dispose()


async def test_a_captured_offer_can_never_be_cleared_or_replaced(
    sessionmaker: Any, truncate_tables: None, test_database_url: str
) -> None:
    """Once captured, the offer is frozen — including "clearing it to redo it".

    Erasing the three columns of a *captured* offer is itself a change of offered
    terms, and is refused, so there is no laundering path back to a rewritable
    row.
    """
    runtime_engine, _runtime_sessions, _job_id, request_id = await _runtime_offer(
        sessionmaker, test_database_url
    )
    try:
        with pytest.raises(DBAPIError) as raised:
            async with runtime_engine.begin() as connection:
                await connection.execute(
                    text(
                        "UPDATE job_requests SET offer_snapshot = NULL, payment_mode = NULL, "
                        "offer_version = NULL WHERE id = :r"
                    ),
                    {"r": request_id},
                )
        assert "immutable" in str(raised.value).lower()
    finally:
        await runtime_engine.dispose()


async def _legacy_pending_request(
    sessionmaker: Any,
    *,
    source_request_id: uuid.UUID,
    source_job_id: uuid.UUID,
    worker_id: uuid.UUID,
) -> uuid.UUID:
    """A genuine pre-Prompt-12 shaped row: PENDING, all provenance ``NULL``.

    ``uq_job_requests_pending_job`` permits one pending offer per listing, so the
    legacy row needs its own listing — exactly as a restored or hand-seeded
    database would present it. The worker is a real, fully eligible account, so
    nothing but the missing provenance can refuse the acceptance below.
    """
    legacy_id = uuid.uuid4()
    async with UnitOfWork(sessionmaker) as uow:
        legacy_job = uuid.uuid4()
        await uow.session.execute(
            text(
                "INSERT INTO jobs (id, code, employer_id, employer_profile_id, trade_id, "
                "state_id, district_id, block_id, title, description, job_type, start_date, "
                "end_date, days_count, start_time, shift_end_time, time_zone, "
                "wage_per_day_paise, funding_plan, status, version, address_text, pincode, "
                "created_at, updated_at, last_activity_at) "
                "SELECT :j, :c, employer_id, employer_profile_id, trade_id, state_id, "
                "district_id, block_id, title, description, job_type, start_date, end_date, "
                "days_count, start_time, shift_end_time, time_zone, wage_per_day_paise, "
                "funding_plan, 'REQUEST_PENDING', 1, address_text, pincode, created_at, "
                "updated_at, last_activity_at FROM jobs WHERE id = :src"
            ),
            {
                "j": legacy_job,
                "c": f"JOB-LEGACY-{legacy_job.int % 10**6:06d}",
                "src": source_job_id,
            },
        )
        await uow.session.execute(
            text(
                "INSERT INTO job_requests (id, job_id, worker_id, employer_id, status, "
                "sent_at, expires_at, source, created_at, updated_at) "
                "SELECT :i, :j, :w, employer_id, 'PENDING', sent_at, expires_at, "
                "'employer_search', created_at, updated_at FROM job_requests WHERE id = :r"
            ),
            {"i": legacy_id, "j": legacy_job, "r": source_request_id, "w": worker_id},
        )
        legacy = await request_repository.request(uow.session, legacy_id)
    assert legacy is not None
    assert legacy.offer_snapshot is None and legacy.payment_mode is None
    assert legacy.offer_version is None
    return legacy_id


async def test_a_legacy_request_can_never_acquire_offered_terms(
    sessionmaker: Any, truncate_tables: None, test_database_url: str
) -> None:
    """A reconstructed agreement is refused, so a legacy offer stays unusable.

    Final gate probe result this pins: with the previous attach-once allowance, an
    ordinary runtime connection could attach an arbitrary ``offer_snapshot``,
    ``payment_mode`` and ``offer_version`` to a legacy ``PENDING`` request and then
    have it **accepted** into a booked assignment — a reconstructed employment
    agreement the worker was never demonstrably offered. There is now no runtime
    path from "no offer" to "an offer", and the row stays permanently incomplete,
    which the service already refuses (``offer_provenance_missing``).
    """
    runtime_engine, runtime_sessions, job_id, request_id = await _runtime_offer(
        sessionmaker, test_database_url
    )
    try:
        refs = await reference_data(sessionmaker)
        legacy_worker, _ = await make_worker(
            sessionmaker, now=dt.datetime(2026, 12, 12, 6, 0, tzinfo=dt.UTC), refs=refs
        )
        legacy_id = await _legacy_pending_request(
            sessionmaker,
            source_request_id=request_id,
            source_job_id=job_id,
            worker_id=legacy_worker,
        )

        # A snapshot matching the live job exactly — the strongest forgery, and the
        # one the probe used to obtain a booking.
        forged = json.dumps(
            {
                "job_id": str(job_id),
                "wage_per_day_paise": 60000,
                "payment_mode": "RECORD_ONLY",
                "snapshot_version": 1,
            }
        )
        for label, statement, params in (
            (
                "full forgery",
                "UPDATE job_requests SET offer_snapshot = CAST(:s AS jsonb), "
                "payment_mode = 'RECORD_ONLY', offer_version = 1 WHERE id = :i",
                {"s": forged, "i": legacy_id},
            ),
            (
                "payment mode only",
                "UPDATE job_requests SET payment_mode = 'RECORD_ONLY' WHERE id = :i",
                {"i": legacy_id},
            ),
            (
                "partial attach (version only)",
                "UPDATE job_requests SET offer_version = 1 WHERE id = :i",
                {"i": legacy_id},
            ),
        ):
            with pytest.raises(DBAPIError) as refused:
                async with runtime_engine.begin() as connection:
                    assert await connection.scalar(text("SELECT current_user")) == "mokama_app"
                    await connection.execute(text(statement), params)
            message = str(refused.value).lower()
            assert "permanently incomplete" in message, (label, message)
            assert "permission denied" not in message, (label, message)

        # The row is untouched and still carries no authoritative provenance.
        async with UnitOfWork(runtime_sessions) as uow:
            row = await request_repository.request(uow.session, legacy_id)
            job_status = await uow.session.scalar(
                text(
                    "SELECT status FROM jobs WHERE id = (SELECT job_id FROM job_requests "
                    "WHERE id = :i)"
                ),
                {"i": legacy_id},
            )
        assert row is not None
        assert row.offer_snapshot is None and row.payment_mode is None
        assert row.offer_version is None
        assert row.status == "PENDING"

        # Consequently it can never be accepted: the service refuses a row with no
        # authoritative provenance rather than inventing terms (D-12-01).
        clock = FrozenClock(dt.datetime(2026, 12, 12, 6, 1, tzinfo=dt.UTC))
        service = RequestService(
            runtime_sessions,
            clock,
            SettingsService(runtime_sessions),
            deployment_payment_mode="RECORD_ONLY",
        )
        with pytest.raises(RequestConflict) as unusable:
            async with UnitOfWork(runtime_sessions) as uow:
                await service.accept(
                    uow.session,
                    principal=Principal(row.worker_id, uuid.uuid4()),
                    request_id=legacy_id,
                )
        assert unusable.value.details["reason"] == "offer_provenance_missing"
        async with UnitOfWork(runtime_sessions) as uow:
            assignments = await uow.session.scalar(text("SELECT count(*) FROM booking_assignments"))
        assert int(assignments or 0) == 0
        assert job_status == "REQUEST_PENDING"

        # A legitimate NEW offer is unaffected: provenance arrives through INSERT,
        # which the row guard never sees.
        async with UnitOfWork(runtime_sessions) as uow:
            fresh = (
                await uow.session.execute(
                    text(
                        "SELECT count(*) FROM job_requests WHERE offer_snapshot IS NOT NULL "
                        "AND payment_mode IS NOT NULL AND offer_version IS NOT NULL"
                    )
                )
            ).scalar()
            fresh_status = await uow.session.scalar(
                text("SELECT status FROM job_requests WHERE id = :r"), {"r": request_id}
            )
        assert int(fresh or 0) >= 1  # the runtime-created offer is intact
        assert fresh_status == "PENDING"
    finally:
        await runtime_engine.dispose()


async def test_offer_guard_is_present_and_not_a_grant_only_protection(
    sessionmaker: Any, truncate_tables: None, test_database_url: str
) -> None:
    """The database, not the application, owns the immutability guarantee."""
    owner_engine, _, _ = await _runtime_engine(test_database_url)
    try:
        async with owner_engine.connect() as connection:
            triggers = (
                (
                    await connection.execute(
                        text(
                            "SELECT tgname FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
                            "WHERE c.relname = 'job_requests' AND NOT t.tgisinternal"
                        )
                    )
                )
                .scalars()
                .all()
            )
            privileges = (
                (
                    await connection.execute(
                        text(
                            "SELECT privilege_type FROM information_schema.table_privileges "
                            "WHERE table_schema = 'public' AND table_name = 'job_requests' "
                            "AND grantee = 'mokama_app'"
                        )
                    )
                )
                .scalars()
                .all()
            )
    finally:
        await owner_engine.dispose()
    assert "trg_job_request_offer_immutable" in triggers
    # The role genuinely holds UPDATE: the trigger is what refuses the write.
    assert "UPDATE" in privileges
    assert "DELETE" in privileges


async def test_no_second_offer_table_was_introduced(
    sessionmaker: Any, truncate_tables: None, test_database_url: str
) -> None:
    """The guard reuses one row; it does not add an offer table.

    ``job_requests`` remains the only request-shaped table, so the offer has no
    second home and cannot diverge from the row it protects.
    """
    owner_engine, _, _ = await _runtime_engine(test_database_url)
    try:
        async with owner_engine.connect() as connection:
            tables = (
                (
                    await connection.execute(
                        text(
                            "SELECT tablename FROM pg_tables WHERE schemaname = 'public' "
                            "AND (tablename LIKE '%offer%' OR tablename LIKE 'job_request%')"
                        )
                    )
                )
                .scalars()
                .all()
            )
            total = await connection.scalar(
                text(
                    "SELECT count(*) FROM pg_tables WHERE schemaname = 'public' "
                    "AND tablename <> 'alembic_version'"
                )
            )
    finally:
        await owner_engine.dispose()
    assert list(tables) == ["job_requests"]
    # Prompt 14 adds one immutable provider-attempt table, not an offer table.
    # Prompt 15 targeted corrections add the mutual early-finish request
    # ledger (work_finish_requests); Prompt 16 adds the additional-hours
    # authorization ledger and the worker attendance-correction ledger. None of
    # them is an offer table.
    # +dispute_allocations (Prompt 17); +hourly_attendance_findings (Prompt 19,
    # owner-approved 0012: append-only attendance evidence, not an offer table).
    # +6 AI tables (Prompt 19, owner-approved 0013): price versions, price closures, budget
    # counters, reservations, attempts and evaluation records. None of them is an offer table.
    # (The earlier inventory counted four; 0013 creates six, so the count was 79 at 0013.)
    # +1 TTS audio index (Prompt 19, D-19-M, 0014): ai_tts_audio. Private index only; the
    # bytes live in private object storage, and it is not an offer table.
    assert total == 80


async def test_accepted_assignment_terms_are_immutable_for_the_runtime_role(
    sessionmaker: Any, truncate_tables: None, test_database_url: str
) -> None:
    """§6: the accepted contract is frozen for the *application* role too.

    ``mokama_app`` holds column-level ``UPDATE`` on every ``booking_assignments``
    column including ``terms_snapshot``, ``payment_mode`` and
    ``snapshot_version``. The guarantee is therefore the established
    ``trg_booking_assignment_terms_immutable`` row guard, not the grant set - and
    it is proven through an authenticated ``mokama_app`` connection, not
    ``SET ROLE``.
    """
    runtime_engine, runtime_sessions, job_id, request_id = await _runtime_offer(
        sessionmaker, test_database_url
    )
    try:
        clock = FrozenClock(dt.datetime(2026, 12, 12, 6, 1, tzinfo=dt.UTC))
        service = RequestService(
            runtime_sessions,
            clock,
            SettingsService(runtime_sessions),
            deployment_payment_mode="RECORD_ONLY",
        )
        async with UnitOfWork(runtime_sessions) as uow:
            worker_id = await uow.session.scalar(
                text("SELECT worker_id FROM job_requests WHERE id = :r"), {"r": request_id}
            )
        async with UnitOfWork(runtime_sessions) as uow:
            await service.accept(
                uow.session,
                principal=Principal(worker_id, uuid.uuid4()),
                request_id=request_id,
            )

        # The runtime role genuinely holds UPDATE on the contract columns...
        async with runtime_engine.connect() as connection:
            columns = (
                (
                    await connection.execute(
                        text(
                            "SELECT column_name FROM information_schema.column_privileges "
                            "WHERE table_schema = 'public' AND table_name = 'booking_assignments' "
                            "AND grantee = 'mokama_app' AND privilege_type = 'UPDATE'"
                        )
                    )
                )
                .scalars()
                .all()
            )
        assert set(columns) >= {"terms_snapshot", "payment_mode", "snapshot_version"}

        # ...and the row guard still refuses every rewrite of the accepted terms.
        for label, statement in (
            (
                "wage",
                "UPDATE booking_assignments SET terms_snapshot = '{\"forged\": true}'::jsonb "
                "WHERE job_id = :j",
            ),
            (
                "payment_mode",
                "UPDATE booking_assignments SET payment_mode = 'ESCROW' WHERE job_id = :j",
            ),
            (
                "snapshot_version",
                "UPDATE booking_assignments SET snapshot_version = 99 WHERE job_id = :j",
            ),
            (
                "accepted_at",
                "UPDATE booking_assignments SET accepted_at = now() WHERE job_id = :j",
            ),
            ("delete", "DELETE FROM booking_assignments WHERE job_id = :j"),
        ):
            with pytest.raises(DBAPIError) as refused:
                async with runtime_engine.begin() as connection:
                    assert await connection.scalar(text("SELECT current_user")) == "mokama_app"
                    await connection.execute(text(statement), {"j": job_id})
            message = str(refused.value).lower()
            assert "immutable" in message or "permanent" in message, (label, message)
            assert "permission denied" not in message, (label, message)

        # The accepted contract is exactly what was offered.
        async with UnitOfWork(runtime_sessions) as uow:
            row = (
                await uow.session.execute(
                    text(
                        "SELECT status, payment_mode, snapshot_version, "
                        "terms_snapshot::text FROM booking_assignments WHERE job_id = :j"
                    ),
                    {"j": job_id},
                )
            ).one()
        assert row[0] == "booked"
        assert row[1] == "RECORD_ONLY"
        assert row[2] == 1
        assert '"wage_per_day_paise": 60000' in row[3]
    finally:
        await runtime_engine.dispose()
