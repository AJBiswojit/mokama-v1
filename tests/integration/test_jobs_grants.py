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
import uuid
from typing import Any

import pytest
import sqlalchemy as sa
from app.core.clock import FrozenClock
from app.core.db import create_sessionmaker
from app.core.uow import UnitOfWork
from app.modules.jobs.schemas import JobCancel, JobPatch, ReasonCode
from app.modules.jobs.service import JobService, Principal
from app.modules.reference.seed import run_seed
from app.modules.reference.settings_service import SettingsService
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import create_async_engine

from tests.integration import jobs_support
from tests.integration.jobs_support import reference_data
from tests.integration.test_honour_merge_gate import _runtime_engine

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
        assert actions == 2  # cancelled generation 1 + pending generation 2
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


@pytest.mark.parametrize("statement", ["UPDATE", "DELETE"])
async def test_job_history_is_append_only_for_the_runtime_role(
    sessionmaker: Any, truncate_tables: None, test_database_url: str, statement: str
) -> None:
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
        }[statement]
        with pytest.raises(ProgrammingError) as raised:
            async with runtime_engine.begin() as connection:
                assert await connection.scalar(text("SELECT current_user")) == "mokama_app"
                await connection.execute(text(sql), {"j": job_id})
        assert "permission denied" in str(raised.value).lower()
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
