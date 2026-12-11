"""Restricted-runtime evidence for the Prompt 10 job paths.

Everything here runs as the real ``mokama_app`` role over an authenticated
connection (never ``SET ROLE``), so the grants in migration ``b4d19c73ae62`` are
what is actually being exercised: sequence allocation, job insert, job update,
listing/detail reads, status-event insert, scheduler intent and the outbox.

Append-only protection is asserted negatively at the end: a runtime process must
not be able to rewrite or erase job history.
"""

from __future__ import annotations

import datetime as dt
import json
import uuid
from typing import Any

import pytest
import sqlalchemy as sa
from app.core.clock import FrozenClock
from app.core.config import Settings
from app.core.db import create_sessionmaker
from app.core.uow import UnitOfWork
from app.modules.jobs.expiry import job_expire
from app.modules.jobs.schemas import JobCancel, JobPatch, ReasonCode
from app.modules.jobs.service import JobService, Principal
from app.modules.reference.seed import run_seed
from app.modules.reference.settings_service import SettingsService
from app.modules.scheduler import repository as scheduler_repository
from app.modules.scheduler import service as scheduler_service
from app.modules.scheduler.contracts import Claim, HandlerContext
from app.workers.outbox_publisher import OutboxPublisher
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import create_async_engine

from tests.integration import jobs_support
from tests.integration.jobs_support import reference_data
from tests.integration.test_honour_merge_gate import _runtime_engine
from tests.integration.test_scheduler_runtime_permissions import (
    OUTBOX_WRITABLE_COLUMNS,
    _FakeRedis,
)

pytestmark = pytest.mark.integration


async def _runtime_password(owner_engine: Any) -> str:
    """Rotate the runtime role password and return it (test-only)."""
    import secrets

    password = secrets.token_urlsafe(24)
    async with owner_engine.begin() as connection:
        command = await connection.scalar(
            text("SELECT format('ALTER ROLE mokama_app PASSWORD %L', CAST(:password AS text))"),
            {"password": password},
        )
        await connection.execute(text(command))
    return password


async def test_mokama_app_can_run_the_whole_prompt_10_lifecycle(
    sessionmaker: Any, truncate_tables: None, test_database_url: str
) -> None:
    """Create → read → edit → cancel, plus the scheduler intent, as ``mokama_app``."""
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    clock = FrozenClock(dt.datetime(2026, 12, 10, 6, 0, tzinfo=dt.UTC))

    # The employer fixtures are created by the owner connection; the job work
    # below runs entirely through the restricted role.
    user, _session_id = await jobs_support.make_employer(sessionmaker, now=clock.now(), refs=refs)

    owner_engine, runtime_engine, _ = await _runtime_engine(test_database_url)
    try:
        password = await _runtime_password(owner_engine)
        runtime_url = sa.engine.make_url(test_database_url).set(
            username="mokama_app", password=password
        )
        await runtime_engine.dispose()
        runtime_engine = create_async_engine(runtime_url, poolclass=sa.pool.NullPool)
        runtime_sessions = create_sessionmaker(runtime_engine)
        service = JobService(runtime_sessions, clock, SettingsService(runtime_sessions))

        body = jobs_support.job_create_body(refs)
        principal = Principal(user_id=user, session_id=uuid.uuid4())
        async with UnitOfWork(runtime_sessions) as uow:
            created = await service.create(uow.session, principal=principal, body=body)
        job_id = uuid.UUID(created["job"]["id"])
        assert created["job"]["code"].startswith("JOB-2026-")
        assert created["job"]["status"] == "OPEN"

        async with UnitOfWork(runtime_sessions) as uow:
            detail = await service.detail(uow.session, principal=principal, job_id=job_id)
        assert detail["id"] == str(job_id)

        async with UnitOfWork(runtime_sessions) as uow:
            edited = await service.edit(
                uow.session,
                principal=principal,
                job_id=job_id,
                body=JobPatch(expected_version=1, title="Runtime-role edited title"),
            )
        assert edited["job"]["version"] == 2

        async with UnitOfWork(runtime_sessions) as uow:
            listed = await service.listing(
                uow.session, principal=principal, statuses=None, before=None, limit=10
            )
        assert [row.id for row in listed] == [job_id]

        # The scheduler intent (a JOB_EXPIRE generation) was written by the
        # runtime role, and the status history rows are present.
        async with runtime_sessions() as session:
            actions = await session.scalar(
                text("SELECT count(*) FROM scheduled_actions WHERE entity_id = :j"),
                {"j": str(job_id)},
            )
            events = await session.scalar(
                text("SELECT count(*) FROM job_status_events WHERE job_id = :j"),
                {"j": str(job_id)},
            )
        assert actions == 3  # cancelled JOB_EXPIRE v1 + JOB_EXPIRE v2 + MATCH_BLAST
        assert events == 2  # created + edited

        async with UnitOfWork(runtime_sessions) as uow:
            cancelled = await service.cancel(
                uow.session,
                principal=principal,
                job_id=job_id,
                body=JobCancel(reason_code=ReasonCode.PLANS_CHANGED),
            )
        assert cancelled["job"]["status"] == "CANCELLED"

        # The expiry notification intent goes through the outbox as this role.
        async with runtime_sessions() as session:
            outbox = await session.scalar(
                text(
                    "SELECT event_type FROM outbox_events WHERE aggregate_id = :j "
                    "AND event_type = 'job.cancelled'"
                ),
                {"j": str(job_id)},
            )
        assert outbox == "job.cancelled"
        await runtime_engine.dispose()
    finally:
        await owner_engine.dispose()


@pytest.mark.parametrize("statement", ["UPDATE", "DELETE", "TRUNCATE"])
async def test_job_history_is_append_only_for_the_runtime_role(
    sessionmaker: Any, truncate_tables: None, test_database_url: str, statement: str
) -> None:
    """``job_status_events`` rejects every history-rewrite DML as the runtime role.

    ``UPDATE``, ``DELETE`` and ``TRUNCATE`` are each rejected by the real
    database with ``permission denied`` - including inside rolled-back
    transactions - and the original records remain readable afterwards with
    their original values.
    """
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    clock = FrozenClock(dt.datetime(2026, 12, 10, 6, 0, tzinfo=dt.UTC))
    user, _ = await jobs_support.make_employer(sessionmaker, now=clock.now(), refs=refs)

    owner_engine, runtime_engine, _ = await _runtime_engine(test_database_url)
    try:
        password = await _runtime_password(owner_engine)
        runtime_engine = create_async_engine(
            sa.engine.make_url(test_database_url).set(username="mokama_app", password=password),
            poolclass=sa.pool.NullPool,
        )
        runtime_sessions = create_sessionmaker(runtime_engine)
        service = JobService(runtime_sessions, clock, SettingsService(runtime_sessions))
        principal = Principal(user_id=user, session_id=uuid.uuid4())
        async with UnitOfWork(runtime_sessions) as uow:
            created = await service.create(
                uow.session, principal=principal, body=jobs_support.job_create_body(refs)
            )
        job_id = created["job"]["id"]

        sql = {
            "UPDATE": "UPDATE job_status_events SET reason = 'tampered' WHERE job_id = :j",
            "DELETE": "DELETE FROM job_status_events WHERE job_id = :j",
            "TRUNCATE": "TRUNCATE job_status_events",
        }[statement]
        with pytest.raises(ProgrammingError) as raised:
            async with runtime_engine.begin() as connection:
                assert await connection.scalar(text("SELECT current_user")) == "mokama_app"
                if statement == "TRUNCATE":
                    await connection.execute(text(sql))
                else:
                    await connection.execute(text(sql), {"j": job_id})
        assert "permission denied" in str(raised.value).lower()

        # The original records survive the rejected attacks with their
        # original values.
        async with runtime_engine.connect() as connection:
            rows = (
                await connection.execute(
                    text(
                        "SELECT to_status, reason FROM job_status_events "
                        "WHERE job_id = :j ORDER BY created_at"
                    ),
                    {"j": job_id},
                )
            ).all()
        assert len(rows) == 1
        assert rows[0][0] == "OPEN"
        assert rows[0][1] != "tampered"
        await runtime_engine.dispose()
    finally:
        await owner_engine.dispose()


async def test_sequence_is_usable_but_not_resettable_by_the_runtime_role(
    sessionmaker: Any, truncate_tables: None, test_database_url: str
) -> None:
    """``USAGE`` (nextval) is granted; ``setval``/``ALTER SEQUENCE`` is not."""
    await run_seed(sessionmaker)
    owner_engine, runtime_engine, _ = await _runtime_engine(test_database_url)
    try:
        password = await _runtime_password(owner_engine)
        runtime_engine = create_async_engine(
            sa.engine.make_url(test_database_url).set(username="mokama_app", password=password),
            poolclass=sa.pool.NullPool,
        )
        async with runtime_engine.begin() as connection:
            allocated = await connection.scalar(text("SELECT nextval('public.jobs_code_seq')"))
        assert isinstance(allocated, int) and allocated >= 1

        for forbidden in (
            "SELECT setval('public.jobs_code_seq', 1, false)",
            "ALTER SEQUENCE public.jobs_code_seq RESTART WITH 1",
        ):
            with pytest.raises(ProgrammingError) as raised:
                async with runtime_engine.begin() as connection:
                    await connection.execute(text(forbidden))
            # PostgreSQL phrases this two ways depending on the statement:
            # "permission denied for sequence" (no USAGE) and "must be owner of
            # sequence" (USAGE but not ownership). Both mean the same thing.
            message = str(raised.value).lower()
            assert "permission denied" in message or "must be owner" in message, message
        await runtime_engine.dispose()
    finally:
        await owner_engine.dispose()


async def test_job_expire_full_lifecycle_via_restricted_runtime(
    sessionmaker: Any,
    truncate_tables: None,
    test_database_url: str,
    test_settings: Settings,
) -> None:
    """The whole ``JOB_EXPIRE`` lifecycle runs as ``mokama_app`` on real PostgreSQL.

    Eligible setup and creation → durable expiry intent → claim → Mode A
    execution → fence validation → ``OPEN→EXPIRED`` transition → immutable
    status event append → outbox intent → action completion → real Prompt 07
    publisher: every job-table write in that chain is performed by the
    restricted role over the runtime engine (never ``SET ROLE``). The privileged
    harness only seeds fixtures and rotates the runtime password. Afterwards the
    outbox lifecycle UPDATE grants are re-read and must still be exactly the ten
    Prompt 09 columns - no privilege broadening of any kind.
    """
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    clock = FrozenClock(dt.datetime(2026, 12, 1, 6, 0, tzinfo=dt.UTC))
    user, _ = await jobs_support.make_employer(sessionmaker, now=clock.now(), refs=refs)

    owner_engine, runtime_engine, _ = await _runtime_engine(test_database_url)
    try:
        password = await _runtime_password(owner_engine)
        runtime_engine = create_async_engine(
            sa.engine.make_url(test_database_url).set(username="mokama_app", password=password),
            poolclass=sa.pool.NullPool,
        )
        runtime_sessions = create_sessionmaker(runtime_engine)
        reader = SettingsService(runtime_sessions)
        service = JobService(runtime_sessions, clock, reader)
        principal = Principal(user_id=user, session_id=uuid.uuid4())

        # 1. Create as the restricted role; the durable JOB_EXPIRE intent is
        #    written in the very same transaction.
        async with UnitOfWork(runtime_sessions) as uow:
            created = await service.create(
                uow.session, principal=principal, body=jobs_support.job_create_body(refs)
            )
        job_id = uuid.UUID(created["job"]["id"])

        async with runtime_sessions() as session:
            intent = (
                await session.execute(
                    text(
                        "SELECT action_type, status, payload::text FROM scheduled_actions "
                        "WHERE entity_id = :j AND action_type = 'JOB_EXPIRE'"
                    ),
                    {"j": str(job_id)},
                )
            ).one()
        assert intent[0] == "JOB_EXPIRE"
        assert intent[1] == "pending"
        deadline = dt.datetime.fromisoformat(json.loads(intent[2])["deadline"])
        # the IST midnight at the end of the start day: 2026-12-21T00:00+05:30
        assert deadline == dt.datetime(2026, 12, 20, 18, 30, tzinfo=dt.UTC)

        # 2. Claim exactly as the engine does - as the restricted role.
        clock.set(deadline + dt.timedelta(seconds=1))
        async with UnitOfWork(runtime_sessions) as uow:
            rows = await scheduler_repository.claim_due(
                uow.session, now=deadline, limit=5, max_attempts=5, lease_seconds=60
            )
        row = next(r for r in rows if r.entity_id == job_id and r.action_type == "JOB_EXPIRE")
        claim = Claim(
            action_id=row.id,
            action_type=row.action_type,
            entity_type=row.entity_type,
            entity_id=row.entity_id,
            logical_key=row.logical_key,
            payload=dict(row.payload or {}),
            lease_token=row.lease_token,
            fencing_token=row.fencing_token,
            attempts=row.attempts,
            original_run_at=row.original_run_at,
        )

        # 3. Mode A execution with real fence validation, then completion.
        async with UnitOfWork(runtime_sessions) as uow:
            ctx = HandlerContext(session=uow.session, claim=claim, clock=clock, settings=reader)
            result = await job_expire(ctx)
            fenced = ctx.fenced_row
            assert fenced is not None
            assert fenced.fencing_token == row.fencing_token
            await scheduler_service.complete_locked(fenced, result=result, now=clock.now())

        # 4. Committed evidence read through the runtime role: the transition,
        #    the immutable status event, the outbox intent and the completion.
        async with runtime_sessions() as session:
            job = (
                await session.execute(
                    text("SELECT status, version FROM jobs WHERE id = :j"), {"j": str(job_id)}
                )
            ).one()
            events = (
                await session.execute(
                    text(
                        "SELECT to_status FROM job_status_events "
                        "WHERE job_id = :j ORDER BY created_at"
                    ),
                    {"j": str(job_id)},
                )
            ).scalars()
            outbox = (
                await session.execute(
                    text(
                        "SELECT event_type, payload::text FROM outbox_events "
                        "WHERE aggregate_id = :j"
                    ),
                    {"j": str(job_id)},
                )
            ).one()
            action = (
                await session.execute(
                    text("SELECT status, result::text FROM scheduled_actions WHERE id = :a"),
                    {"a": str(claim.action_id)},
                )
            ).one()
        assert (job[0], job[1]) == ("EXPIRED", 2)
        assert list(events) == ["OPEN", "EXPIRED"]
        assert outbox[0] == "job.expired"
        payload = json.loads(outbox[1])
        assert payload == {"user_id": str(user), "job_id": str(job_id), "origin": "expiry"}
        assert action[0] == "done"
        assert json.loads(action[1])["job_id"] == str(job_id)

        # 5. The real Prompt 07 publisher materializes job_expired for the
        #    owning employer, and repeat processing cannot duplicate it.
        settings = jobs_support.app_settings(test_settings)
        publisher = OutboxPublisher(runtime_sessions, settings, clock, _FakeRedis())  # type: ignore[arg-type]
        first = await publisher.run_once()
        assert first == {"claimed": 1, "processed": 1, "failed": 0}
        async with runtime_sessions() as session:
            notification = (
                await session.execute(
                    text(
                        "SELECT notification_type, user_id, rendered_title, rendered_body "
                        "FROM notifications"
                    )
                )
            ).one()
            delivery = (
                await session.execute(
                    text("SELECT channel, status, outcome FROM notification_deliveries")
                )
            ).one()
        assert notification[0] == "job_expired"
        assert notification[1] == user
        assert notification[2] and notification[3]
        assert delivery[0] == "in_app"
        assert delivery[1] == "delivered"
        assert delivery[2] == "confirmed"
        second = await publisher.run_once()
        assert second == {"claimed": 0, "processed": 0, "failed": 0}

        # 6. The exact ten outbox lifecycle UPDATE grants survive unchanged.
        async with runtime_engine.connect() as connection:
            writable = set(
                (
                    await connection.execute(
                        text(
                            "SELECT column_name FROM information_schema.column_privileges "
                            "WHERE grantee = 'mokama_app' AND table_name = 'outbox_events' "
                            "AND privilege_type = 'UPDATE'"
                        )
                    )
                )
                .scalars()
                .all()
            )
        assert writable == OUTBOX_WRITABLE_COLUMNS
        await runtime_engine.dispose()
    finally:
        await owner_engine.dispose()
