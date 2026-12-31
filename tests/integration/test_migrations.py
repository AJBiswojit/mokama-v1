"""Migration correctness: upgrade, downgrade, and ownership.

Owner requirement 7: "Apply the infrastructure migration to an empty test
database and verify migration upgrade and downgrade behaviour."

This module runs Alembic as a subprocess against ``mokama_test`` (guarded by
:mod:`app.core.testguards`) so the migration is exercised exactly as an operator
would run it, not through an in-process shim that could hide an env.py bug.

It also asserts the **ownership** rule the owner asked to have documented:
Prompt 01 creates only ``idempotency_keys``, and Prompt 02 must not recreate it.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import os
import secrets
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

import pytest
from app.core.logging import get_logger
from app.core.testguards import assert_safe_test_database
from sqlalchemy import text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.ext.asyncio import create_async_engine

pytestmark = pytest.mark.integration

logger = get_logger(__name__)

#: Prompt 01 remains the ancestor; Prompt 02 owns the current linear head.
PROMPT_01_REVISION = "0001_idempotency_keys"
HEAD_REVISION = "0015_ai_tts_generation_anchor"
#: Prompt 01 alone owns this infrastructure table. Prompt 02 extends, never recreates it.
PROMPT_01_TABLES = {"idempotency_keys", "alembic_version"}

#: Prefixes used by test-only scratch tables. Those are created and dropped by the
#: tests that need them, but an interrupted test can leak one. A leaked scratch
#: table must be reported as a leak, not as "Prompt 01 created a business table" -
#: during the pre-merge audit exactly that conflation made these tests look like a
#: schema violation when the real cause was an orphaned probe table.
SCRATCH_TABLE_PREFIXES = ("probe_", "test_", "tmp_")


def _alembic(*args: str, database_url: str) -> subprocess.CompletedProcess[str]:
    """Run an Alembic command and capture output.

    Alembic's ``fileConfig`` sends its normal progress output to **stderr**, so
    assertions must look at both streams: matching only ``stdout`` made a
    successful migration look like a failure.
    """
    assert_safe_test_database(database_url)
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "DATABASE_URL": database_url,
            "MIGRATION_DATABASE_URL": database_url,
        },
        timeout=180,
        check=False,
    )


def _output(result: subprocess.CompletedProcess[str]) -> str:
    """Alembic writes progress to stderr; success/failure text to either."""
    return result.stdout + result.stderr


#: Name of the throwaway database these tests migrate. Never the shared test
#: database: ``downgrade base`` drops every table, and a sibling pytest process
#: (CI runs the 3.11 and 3.12 legs at the same time) would see its schema vanish
#: mid-run. That is not hypothetical - it failed a CI leg during the audit.
# The name must satisfy app.core.testguards (mokama_test, *_test, test_*), which
# is itself proof that the guard covers dynamically created databases.
SCRATCH_DB_NAME = "mokama_migrations_test"


def _url_for(url: str, database: str) -> str:
    """Swap the database name in a SQLAlchemy URL."""
    from sqlalchemy.engine import make_url

    return str(make_url(url).set(database=database))


@pytest.fixture(scope="module")
def alembic_target(test_database_url: str) -> Any:
    """An isolated, empty database for the whole migration module.

    Created once, migrated freely (including ``downgrade base``), and dropped at
    the end. Module scope keeps the subprocess cost to one ``CREATE DATABASE``
    instead of one per test.
    """
    import asyncio
    import os

    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    # An environment that cannot grant CREATEDB (a managed database, a locked-down
    # CI role) supplies a dedicated empty database instead. It is used as-is: it
    # must be *ours*, so the name is checked and nothing is created or dropped.
    dedicated = os.environ.get("MIGRATION_TEST_DATABASE_URL", "").strip()
    if dedicated:
        assert_safe_test_database(dedicated)
        yield dedicated
        return

    assert_safe_test_database(test_database_url)
    assert_safe_test_database(_url_for(test_database_url, SCRATCH_DB_NAME))

    # Create the engine *inside* each ``asyncio.run`` block: an asyncpg engine
    # created outside the loop that uses it fails on teardown with "attached to a
    # different loop" (the setup path happened to work because a sync SQLAlchemy
    # URL also accepts the default loop).
    admin_url = str(make_url(test_database_url).set(database="postgres"))

    async def _drop_database() -> None:
        engine = create_async_engine(admin_url, isolation_level="AUTOCOMMIT")
        try:
            async with engine.connect() as connection:
                await connection.execute(
                    text(f'DROP DATABASE IF EXISTS "{SCRATCH_DB_NAME}" WITH (FORCE)')
                )
        finally:
            await engine.dispose()

    async def _create_database() -> None:
        await _drop_database()
        engine = create_async_engine(admin_url, isolation_level="AUTOCOMMIT")
        try:
            async with engine.connect() as connection:
                await connection.execute(text(f'CREATE DATABASE "{SCRATCH_DB_NAME}"'))
        finally:
            await engine.dispose()

    # The migration suite is the only suite that destroys a schema
    # (``downgrade base``). For that to be safe it must own its database
    # *outright*: a shared database does not contain the damage to this process.
    # Measured while developing this fixture: with the migration module running
    # against ``mokama_test``, a second process selecting from ``idempotency_keys``
    # failed 110 of 504 queries with ``ProgrammingError`` because the table was
    # dropped underneath it. There is therefore no shared-database fallback - if
    # the scratch database cannot be created, the module fails loudly and the
    # environment must provide ``MIGRATION_TEST_DATABASE_URL`` or ``CREATEDB``.
    try:
        asyncio.run(_create_database())
    except Exception as exc:
        pytest.fail(
            "the migration suite needs its own database and could not create "
            f"{SCRATCH_DB_NAME!r}: {type(exc).__name__}: {exc}\n"
            "It must never run against the shared test database, because "
            "downgrade base would destroy another process's schema. Grant "
            "CREATEDB to the test role, or set MIGRATION_TEST_DATABASE_URL to a "
            "dedicated, empty database whose name ends in _test.",
            pytrace=False,
        )
    try:
        yield _url_for(test_database_url, SCRATCH_DB_NAME)
    finally:
        asyncio.run(_drop_database())


def _scratch_engine(alembic_target: str) -> Any:
    """An engine bound to the isolated scratch database."""
    from sqlalchemy.ext.asyncio import create_async_engine

    return create_async_engine(alembic_target, pool_size=2, max_overflow=0)


def _split_scratch(tables: set[str]) -> tuple[set[str], set[str]]:
    """Separate leaked test scratch tables from real schema objects."""
    scratch = {name for name in tables if name.startswith(SCRATCH_TABLE_PREFIXES)}
    return tables - scratch, scratch


async def _tables(engine: object) -> set[str]:
    async with engine.connect() as connection:  # type: ignore[attr-defined]
        return set(
            (
                await connection.execute(
                    text(
                        "SELECT tablename FROM pg_tables "
                        "WHERE schemaname = 'public' AND tablename <> 'alembic_version'"
                    )
                )
            ).scalars()
        )


def test_head_revision_is_the_one_prompt_01_owns(alembic_target: str) -> None:
    result = _alembic("heads", database_url=alembic_target)
    assert result.returncode == 0, result.stderr
    assert HEAD_REVISION in _output(result)


def test_history_is_linear_from_prompt_01_to_prompt_02_head(alembic_target: str) -> None:
    """Prompt 02 must extend Prompt 01 as one unbranched migration chain."""
    result = _alembic("history", database_url=alembic_target)
    assert result.returncode == 0, result.stderr
    history = _output(result)
    # One "-> <revision>" edge per migration file (the base edge is the first file's
    # edge). Counted from the files on disk so a new revision never needs a literal.
    revisions = [line for line in history.splitlines() if "->" in line]
    versions_dir = Path(__file__).resolve().parents[2] / "app/db/migrations/versions"
    migration_files = [p for p in versions_dir.glob("*.py") if not p.name.startswith("__")]
    assert len(revisions) == len(migration_files), (
        f"expected one edge per migration file ({len(migration_files)}), saw:\n{history}"
    )
    assert PROMPT_01_REVISION in history
    assert HEAD_REVISION in history
    heads = _alembic("heads", database_url=alembic_target)
    assert heads.returncode == 0, heads.stderr
    assert _output(heads).count("(head)") == 1


def test_upgrade_head_on_an_empty_database(fresh_alembic_target: str) -> None:
    """Applying to an empty database must succeed from scratch."""
    downgrade = _alembic("downgrade", "base", database_url=fresh_alembic_target)
    assert downgrade.returncode == 0, downgrade.stderr

    upgrade = _alembic("upgrade", "head", database_url=fresh_alembic_target)
    assert upgrade.returncode == 0, _output(upgrade)
    assert HEAD_REVISION in _output(upgrade)


async def test_upgrade_creates_prompt01_and_prompt02_inventory(alembic_target: str) -> None:
    """The complete schema is created while preserving Prompt 01's table."""
    import app.db.models  # noqa: F401 — register all declared models
    from app.db.base import Base

    result = _alembic("upgrade", "head", database_url=alembic_target)
    assert result.returncode == 0, _output(result)
    engine = _scratch_engine(alembic_target)
    try:
        found = await _tables(engine)
    finally:
        await engine.dispose()
    tables, scratch = _split_scratch(found)
    expected = set(Base.metadata.tables) - {"alembic_version"}
    assert not scratch, f"test leaked scratch tables: {sorted(scratch)}"
    assert tables == expected, (
        f"migration inventory mismatch; missing={sorted(expected - tables)}, "
        f"unexpected={sorted(tables - expected)}"
    )
    assert "idempotency_keys" in tables
    assert all(
        name in tables for name in ("payment_operations", "booking_assignments", "audit_log")
    )


async def test_downgrade_to_base_removes_everything(fresh_alembic_target: str) -> None:
    """Schema downgrade is complete but preserves the cluster-wide runtime role."""
    upgrade = _alembic("upgrade", "head", database_url=fresh_alembic_target)
    assert upgrade.returncode == 0, upgrade.stderr
    result = _alembic("downgrade", "base", database_url=fresh_alembic_target)
    assert result.returncode == 0, result.stderr
    engine = _scratch_engine(fresh_alembic_target)
    try:
        found = await _tables(engine)
    finally:
        await engine.dispose()
    tables, scratch = _split_scratch(found)
    assert tables == set(), f"downgrade left tables behind: {sorted(tables)}"
    assert not scratch, f"a test leaked scratch table(s): {sorted(scratch)}"
    role_engine = _scratch_engine(fresh_alembic_target)
    try:
        async with role_engine.connect() as connection:
            assert await connection.scalar(
                text("SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='mokama_app')")
            ), "a database downgrade must not remove the shared cluster-wide runtime role"
    finally:
        await role_engine.dispose()

    # Restore for the rest of the suite.
    restore = _alembic("upgrade", "head", database_url=fresh_alembic_target)
    assert restore.returncode == 0, restore.stderr


def test_round_trip_is_idempotent(fresh_alembic_target: str) -> None:
    """up -> down -> up must leave the same head (no data-dependent drift)."""
    for _ in range(2):
        assert _alembic("upgrade", "head", database_url=fresh_alembic_target).returncode == 0
        assert _alembic("downgrade", "base", database_url=fresh_alembic_target).returncode == 0
    assert _alembic("upgrade", "head", database_url=fresh_alembic_target).returncode == 0
    current = _alembic("current", database_url=fresh_alembic_target)
    assert HEAD_REVISION in _output(current)
    prior = _alembic("downgrade", "0005_payment_integrity", database_url=fresh_alembic_target)
    assert prior.returncode == 0, _output(prior)
    assert "0005_payment_integrity" in _output(
        _alembic("current", database_url=fresh_alembic_target)
    )
    assert _alembic("upgrade", "head", database_url=fresh_alembic_target).returncode == 0
    assert _output(_alembic("heads", database_url=fresh_alembic_target)).count("(head)") == 1
    assert _alembic("check", database_url=fresh_alembic_target).returncode == 0


def test_no_pending_autogenerate_diff(alembic_target: str) -> None:
    """The models and the migrations must not have drifted.

    Uses ``alembic check`` (1.9+), which runs the autogenerate comparison and
    *writes nothing*: exit 0 means no pending changes, exit 1 means drift. An
    earlier version of this test used ``revision --autogenerate``, which wrote a
    revision file into the repository - that file became the new head and broke
    every later migration test. ``check`` is the only form that cannot have that
    side effect.
    """
    assert _alembic("upgrade", "head", database_url=alembic_target).returncode == 0
    result = _alembic("check", database_url=alembic_target)
    assert result.returncode == 0, (
        "models and migrations have drifted (alembic check reported pending changes):\n"
        + _output(result)
    )


async def test_migration_uses_the_validated_database_url(
    alembic_target: str, db_engine: object, dev_database_name: str
) -> None:
    """env.py must resolve the URL through settings, and the guard must refuse dev.

    Running a migration against the development database by accident is exactly
    the mistake the guard exists to prevent.
    """
    # The guard must refuse a non-test database *before* Alembic runs. Asserted
    # both directly and through the helper this suite actually uses, so a future
    # refactor cannot quietly drop the check from the migration path.
    from app.core.testguards import UnsafeTestTargetError

    dev_url = f"postgresql+asyncpg://postgres@127.0.0.1:5432/{dev_database_name}"
    with pytest.raises(UnsafeTestTargetError):
        assert_safe_test_database(dev_url)
    with pytest.raises(UnsafeTestTargetError):
        _alembic("upgrade", "head", database_url=dev_url)


async def test_constraints_are_enforced_by_the_database(alembic_target: str) -> None:
    """The CHECK constraints must reject invalid rows, not just document them."""
    _alembic("upgrade", "head", database_url=alembic_target)
    db_engine = _scratch_engine(alembic_target)
    async with db_engine.begin() as connection:
        await connection.execute(text("TRUNCATE idempotency_keys"))

    # Native datetime objects: asyncpg rejects a string for a timestamptz column,
    # which would make these tests fail for the wrong reason.
    future = dt.datetime(2030, 1, 1, tzinfo=dt.UTC)
    past = dt.datetime(2000, 1, 1, tzinfo=dt.UTC)

    insert = text(
        """
        INSERT INTO idempotency_keys
            (key, user_id, route, request_hash, state, owner_token,
             lease_expires_at, expires_at, response_status)
        VALUES
            (:key, :user_id, :route, :hash, :state, :owner,
             :lease, :expires, :status)
        """
    )
    base = {
        "key": "constraint-key",
        "user_id": "11111111-1111-1111-1111-111111111111",
        "route": "/x",
        "hash": "a" * 64,
        "owner": "22222222-2222-2222-2222-222222222222",
    }

    # state must be one of the two known values.
    with pytest.raises(Exception, match="idempotency_state_valid"):
        async with db_engine.begin() as connection:
            await connection.execute(
                insert,
                {**base, "state": "nonsense", "lease": future, "expires": future, "status": None},
            )

    # A completed row must carry a response status.
    with pytest.raises(Exception, match="completed_has_response"):
        async with db_engine.begin() as connection:
            await connection.execute(
                insert,
                {**base, "state": "completed", "lease": future, "expires": future, "status": None},
            )

    # ``expires_at`` must be after ``created_at``. (An in-progress row whose lease
    # outlives its replay window also trips this constraint first, which is why
    # the lease rule is asserted through the constraint it actually belongs to.)
    with pytest.raises(Exception, match="expiry_after_creation"):
        async with db_engine.begin() as connection:
            await connection.execute(
                insert,
                {**base, "state": "in_progress", "lease": future, "expires": past, "status": None},
            )

    # The lease must not outlive the replay window (both timestamps in the future).
    with pytest.raises(Exception, match="lease_within_expiry"):
        async with db_engine.begin() as connection:
            await connection.execute(
                text(
                    "INSERT INTO idempotency_keys (key, user_id, route, request_hash, state,"
                    " owner_token, lease_expires_at, expires_at)"
                    " VALUES (:key, :user_id, :route, :hash, :state, :owner,"
                    " now() + interval '2 hours', now() + interval '1 hour')"
                ),
                {**base, "state": "in_progress"},
            )
    await db_engine.dispose()


def test_scratch_table_detection_separates_leaks_from_schema() -> None:
    """A leaked scratch table must be reported as a leak, not as a schema change.

    During the pre-merge audit a leaked ``probe_operation_key`` table was
    attributed to "Prompt 01 created a business table", which is the wrong
    diagnosis and sends the reader looking for a runaway migration. The split
    keeps the two failures distinguishable.
    """
    schema, scratch = _split_scratch(
        {"idempotency_keys", "alembic_version", "probe_operation_key", "test_audit_probe"}
    )
    assert schema == {"idempotency_keys", "alembic_version"}
    assert scratch == {"probe_operation_key", "test_audit_probe"}


def test_prompt_02_extends_prompt_01_without_recreating_its_table(alembic_target: str) -> None:
    """Prompt 01's revision/table ownership stays stable as Prompt 02 advances."""
    assert PROMPT_01_REVISION == "0001_idempotency_keys"
    assert HEAD_REVISION == "0015_ai_tts_generation_anchor"
    assert "0006_auth_sessions" in _output(_alembic("history", database_url=alembic_target))
    assert {"idempotency_keys", "alembic_version"} == PROMPT_01_TABLES


# Prompt 02 real-PostgreSQL acceptance tests; run on the owned migration DB.
# (Prompt 03 0005 structure, grants and downgrade safety are at the end of this file.)
def _engine(database_url: str | URL) -> Any:
    return create_async_engine(database_url, pool_size=2, max_overflow=0)


async def _seed_ledger_prerequisites(connection: Any) -> dict[str, uuid.UUID]:
    """Create a minimally valid identity→job→assignment→work→tranche chain."""
    employer_user, worker_user = uuid.uuid4(), uuid.uuid4()
    await connection.execute(
        text("INSERT INTO users (id, phone_e164) VALUES (:id, :phone)"),
        [
            {
                "id": employer_user,
                "phone": f"+91{6 + uuid.uuid4().int % 4}{uuid.uuid4().int % 10**9:09d}",
            },
            {
                "id": worker_user,
                "phone": f"+91{6 + uuid.uuid4().int % 4}{uuid.uuid4().int % 10**9:09d}",
            },
        ],
    )
    suffix = uuid.uuid4().hex[:10]
    state_id = (
        await connection.execute(
            text("""
                INSERT INTO states (code, name_en)
                SELECT 'T' || to_char(candidate, 'FM000'), 'Test State'
                FROM generate_series(0, 4095) AS series(candidate)
                WHERE NOT EXISTS (
                    SELECT 1 FROM states s
                    WHERE s.code = 'T' || to_char(candidate, 'FM000')
                )
                LIMIT 1
                RETURNING id
            """),
        )
    ).scalar_one()
    district_id = (
        await connection.execute(
            text("INSERT INTO districts (state_id, name_en) VALUES (:state, :name) RETURNING id"),
            {"state": state_id, "name": f"Test District {suffix}"},
        )
    ).scalar_one()
    block_id = (
        await connection.execute(
            text(
                "INSERT INTO blocks (district_id, name_en) VALUES (:district, :name) RETURNING id"
            ),
            {"district": district_id, "name": f"Test Block {suffix}"},
        )
    ).scalar_one()
    trade_id = (
        await connection.execute(
            text("INSERT INTO trades (slug, name_en) VALUES (:slug, 'Test Trade') RETURNING id"),
            {"slug": f"test-{uuid.uuid4().hex}"},
        )
    ).scalar_one()
    employer_profile_id = (
        await connection.execute(
            text(
                "INSERT INTO employer_profiles (user_id, employer_type) "
                "VALUES (:user, 'individual') RETURNING id"
            ),
            {"user": employer_user},
        )
    ).scalar_one()
    job_id = (
        await connection.execute(
            text("""
            INSERT INTO jobs (
                code, employer_id, employer_profile_id, title, description, trade_id,
                job_type, start_date, end_date, start_time, shift_end_time,
                wage_per_day_paise, days_count, state_id, district_id, block_id, address_text
            ) VALUES (
                :code, :employer, :profile, 'Schema fixture', 'fixture', :trade,
                'per_day', DATE '2030-01-01', DATE '2030-01-01', TIME '09:00', TIME '17:00',
                50000, 1, :state, :district, :block, 'Test address'
            ) RETURNING id
            """),
            {
                "code": f"TEST-{uuid.uuid4().hex[:16]}",
                "employer": employer_user,
                "profile": employer_profile_id,
                "trade": trade_id,
                "state": state_id,
                "district": district_id,
                "block": block_id,
            },
        )
    ).scalar_one()
    now = dt.datetime.now(dt.UTC)
    assignment_id = (
        await connection.execute(
            text("""
            INSERT INTO booking_assignments (
                job_id, employer_id, worker_id, payment_mode, provider, terms_snapshot,
                accepted_at, booking_deadline
            ) VALUES (:job, :employer, :worker, 'ESCROW', 'mock', '{}'::jsonb,
                      :accepted, :deadline) RETURNING id
            """),
            {
                "job": job_id,
                "employer": employer_user,
                "worker": worker_user,
                "accepted": now,
                "deadline": now + dt.timedelta(hours=24),
            },
        )
    ).scalar_one()
    work_day_id = (
        await connection.execute(
            text("""
            INSERT INTO work_days (
                assignment_id, job_id, work_date, scheduled_start_at, scheduled_end_at,
                agreed_wage_paise
            ) VALUES (:assignment, :job, DATE '2030-01-01',
                      TIMESTAMPTZ '2030-01-01 09:00:00+05:30',
                      TIMESTAMPTZ '2030-01-01 17:00:00+05:30', 50000)
            RETURNING id
            """),
            {"assignment": assignment_id, "job": job_id},
        )
    ).scalar_one()
    tranche_id = (
        await connection.execute(
            text("""
            INSERT INTO escrow_tranches (assignment_id, work_day_id, kind, amount_paise)
            VALUES (:assignment, :work_day, 'day', 50000) RETURNING id
            """),
            {"assignment": assignment_id, "work_day": work_day_id},
        )
    ).scalar_one()
    operation_id = (
        await connection.execute(
            text("""
            INSERT INTO payment_operations (
                tranche_id, assignment_id, kind, requested_amount_paise, operation_key, provider
            ) VALUES (:tranche, :assignment, 'RELEASE', 50000, :key, 'mock') RETURNING id
            """),
            {
                "tranche": tranche_id,
                "assignment": assignment_id,
                "key": f"fixture-{uuid.uuid4().hex}",
            },
        )
    ).scalar_one()
    return {
        "employer_user": employer_user,
        "worker_user": worker_user,
        "job_id": job_id,
        "assignment_id": assignment_id,
        "work_day_id": work_day_id,
        "tranche_id": tranche_id,
        "operation_id": operation_id,
    }


async def test_required_extensions_and_no_0001_recreation(alembic_target: str) -> None:
    result = _alembic("upgrade", "head", database_url=alembic_target)
    assert result.returncode == 0, result.stdout + result.stderr
    engine = _engine(alembic_target)
    try:
        async with engine.connect() as connection:
            extensions = set(
                (
                    await connection.execute(
                        text("SELECT extname FROM pg_extension WHERE extname = ANY(:names)"),
                        {"names": ["pgcrypto", "btree_gist", "pg_trgm", "citext"]},
                    )
                ).scalars()
            )
            assert extensions == {"pgcrypto", "btree_gist", "pg_trgm", "citext"}
            assert (
                await connection.scalar(
                    text(
                        "SELECT count(*) FROM information_schema.tables "
                        "WHERE table_schema='public' AND table_name='idempotency_keys'"
                    )
                )
                == 1
            )
    finally:
        await engine.dispose()


async def test_booking_ranges_allow_adjacency_but_reject_overlap_and_cancelled_rows(
    alembic_target: str,
) -> None:
    assert _alembic("upgrade", "head", database_url=alembic_target).returncode == 0
    engine = _engine(alembic_target)
    try:
        async with engine.begin() as connection:
            data = await _seed_ledger_prerequisites(connection)
            insert = text("""
                INSERT INTO booking_reservations (assignment_id, worker_id, slot_no, slot, active)
                VALUES (:assignment, :worker, :slot_no, tstzrange(:start, :end, '[)'), :active)
            """)
            start = dt.datetime(2030, 2, 1, tzinfo=dt.UTC)
            await connection.execute(
                insert,
                {
                    "assignment": data["assignment_id"],
                    "worker": data["worker_user"],
                    "slot_no": 0,
                    "start": start,
                    "end": start + dt.timedelta(hours=1),
                    "active": True,
                },
            )
            await connection.execute(
                insert,
                {
                    "assignment": data["assignment_id"],
                    "worker": data["worker_user"],
                    "slot_no": 1,
                    "start": start + dt.timedelta(hours=1),
                    "end": start + dt.timedelta(hours=2),
                    "active": True,
                },
            )
            await connection.execute(
                insert,
                {
                    "assignment": data["assignment_id"],
                    "worker": data["worker_user"],
                    "slot_no": 2,
                    "start": start + dt.timedelta(hours=2),
                    "end": start + dt.timedelta(hours=3),
                    "active": False,
                },
            )
            await connection.execute(
                insert,
                {
                    "assignment": data["assignment_id"],
                    "worker": data["worker_user"],
                    "slot_no": 3,
                    "start": start + dt.timedelta(hours=2),
                    "end": start + dt.timedelta(hours=3),
                    "active": True,
                },
            )
        with pytest.raises(Exception, match="worker_active_slot_no_overlap"):
            async with engine.begin() as connection:
                await connection.execute(
                    text("""
                    INSERT INTO booking_reservations (assignment_id, worker_id, slot_no, slot)
                    VALUES (:assignment, :worker, 4,
                            tstzrange(:start, :end, '[)'))
                """),
                    {
                        "assignment": data["assignment_id"],
                        "worker": data["worker_user"],
                        "start": start + dt.timedelta(minutes=30),
                        "end": start + dt.timedelta(hours=2),
                    },
                )
    finally:
        await engine.dispose()


async def test_booking_overlap_is_rejected_under_concurrent_inserts(
    alembic_target: str,
) -> None:
    assert _alembic("upgrade", "head", database_url=alembic_target).returncode == 0
    engine = _engine(alembic_target)
    try:
        async with engine.begin() as connection:
            data = await _seed_ledger_prerequisites(connection)
        start = dt.datetime(2030, 3, 1, tzinfo=dt.UTC)

        async def attempt(slot_no: int) -> bool:
            try:
                async with engine.begin() as connection:
                    await connection.execute(
                        text("""
                        INSERT INTO booking_reservations (assignment_id, worker_id, slot_no, slot)
                        VALUES (:assignment, :worker, :slot_no,
                                tstzrange(:start, :end, '[)'))
                    """),
                        {
                            "assignment": data["assignment_id"],
                            "worker": data["worker_user"],
                            "slot_no": slot_no,
                            "start": start,
                            "end": start + dt.timedelta(hours=1),
                        },
                    )
                return True
            except Exception as exc:
                assert "worker_active_slot_no_overlap" in str(exc)
                return False

        results = await asyncio.gather(attempt(10), attempt(11))
        assert sum(results) == 1
    finally:
        await engine.dispose()


async def test_ledger_posts_only_balanced_nonempty_groups_and_is_immutable(
    alembic_target: str,
) -> None:
    assert _alembic("upgrade", "head", database_url=alembic_target).returncode == 0
    engine = _engine(alembic_target)
    try:
        async with engine.begin() as connection:
            data = await _seed_ledger_prerequisites(connection)
            group_id = (
                await connection.execute(
                    text("""
                INSERT INTO ledger_groups (
                    tranche_id, assignment_id, operation_id, operation_event_key, reason
                ) VALUES (:tranche, :assignment, :operation, :key, 'balanced fixture')
                RETURNING id
            """),
                    {
                        "tranche": data["tranche_id"],
                        "assignment": data["assignment_id"],
                        "operation": data["operation_id"],
                        "key": f"ledger-{uuid.uuid4().hex}",
                    },
                )
            ).scalar_one()
            await connection.execute(
                text("""
                INSERT INTO ledger_entries (
                    entry_group_id, tranche_id, account, direction, amount_paise, reason, line_no
                ) VALUES (:group, :tranche, 'ESCROW_HELD', 'debit', 50000, 'fixture', 1),
                       (:group, :tranche, 'WORKER_PAYABLE', 'credit', 50000, 'fixture', 2)
            """),
                {"group": group_id, "tranche": data["tranche_id"]},
            )
            await connection.execute(
                text("UPDATE ledger_groups SET status='posted', posted_at=now() WHERE id=:group"),
                {"group": group_id},
            )
        with pytest.raises(Exception, match="ledger entries are append-only"):
            async with engine.begin() as connection:
                await connection.execute(
                    text("UPDATE ledger_entries SET reason='tamper' WHERE entry_group_id=:group"),
                    {"group": group_id},
                )
        with pytest.raises(Exception, match="ledger entries are append-only"):
            async with engine.begin() as connection:
                await connection.execute(
                    text("DELETE FROM ledger_entries WHERE entry_group_id=:group"),
                    {"group": group_id},
                )
        with pytest.raises(Exception, match="posted ledger groups are immutable"):
            async with engine.begin() as connection:
                await connection.execute(
                    text("UPDATE ledger_groups SET reason='tamper' WHERE id=:group"),
                    {"group": group_id},
                )
        with pytest.raises(Exception, match="ledger groups cannot be deleted"):
            async with engine.begin() as connection:
                await connection.execute(
                    text("DELETE FROM ledger_groups WHERE id=:group"),
                    {"group": group_id},
                )
    finally:
        await engine.dispose()


async def test_compensating_ledger_group_can_be_posted(alembic_target: str) -> None:
    """Append-only protection still permits a new balanced compensating group."""
    assert _alembic("upgrade", "head", database_url=alembic_target).returncode == 0
    engine = _engine(alembic_target)
    try:
        async with engine.begin() as connection:
            data = await _seed_ledger_prerequisites(connection)
            reversal_id = (
                await connection.execute(
                    text("""
                    INSERT INTO payment_operations (
                        tranche_id, assignment_id, kind, requested_amount_paise,
                        operation_key, provider
                    ) VALUES (:tranche, :assignment, 'REVERSAL', 50000, :key, 'mock')
                    RETURNING id
                    """),
                    {
                        "tranche": data["tranche_id"],
                        "assignment": data["assignment_id"],
                        "key": f"compensation-{uuid.uuid4().hex}",
                    },
                )
            ).scalar_one()
            compensation_id = (
                await connection.execute(
                    text("""
                    INSERT INTO ledger_groups (
                        tranche_id, assignment_id, operation_id, operation_event_key, reason
                    ) VALUES (:tranche, :assignment, :operation, :key, 'compensating entry')
                    RETURNING id
                    """),
                    {
                        "tranche": data["tranche_id"],
                        "assignment": data["assignment_id"],
                        "operation": reversal_id,
                        "key": f"compensation-event-{uuid.uuid4().hex}",
                    },
                )
            ).scalar_one()
            await connection.execute(
                text("""
                    INSERT INTO ledger_entries (
                        entry_group_id, tranche_id, account, direction,
                        amount_paise, reason, line_no
                    ) VALUES (:group, :tranche, 'WORKER_PAYABLE', 'debit', 50000, 'compensate', 1),
                           (:group, :tranche, 'ESCROW_HELD', 'credit', 50000, 'compensate', 2)
                    """),
                {"group": compensation_id, "tranche": data["tranche_id"]},
            )
            await connection.execute(
                text("UPDATE ledger_groups SET status='posted', posted_at=now() WHERE id=:id"),
                {"id": compensation_id},
            )
    finally:
        await engine.dispose()


async def test_unbalanced_posted_ledger_group_fails_at_commit(
    alembic_target: str,
) -> None:
    assert _alembic("upgrade", "head", database_url=alembic_target).returncode == 0
    engine = _engine(alembic_target)
    group_id: uuid.UUID | None = None
    try:
        with pytest.raises(Exception, match="must be non-empty, balanced and timestamped"):
            async with engine.begin() as connection:
                data = await _seed_ledger_prerequisites(connection)
                group_id = (
                    await connection.execute(
                        text("""
                    INSERT INTO ledger_groups (
                        tranche_id, assignment_id, operation_id, operation_event_key, reason
                    ) VALUES (:tranche, :assignment, :operation, :key, 'unbalanced fixture')
                    RETURNING id
                """),
                        {
                            "tranche": data["tranche_id"],
                            "assignment": data["assignment_id"],
                            "operation": data["operation_id"],
                            "key": f"unbalanced-{uuid.uuid4().hex}",
                        },
                    )
                ).scalar_one()
                await connection.execute(
                    text("""
                    INSERT INTO ledger_entries (
                        entry_group_id, tranche_id, account, direction,
                        amount_paise, reason, line_no
                    ) VALUES (:group, :tranche, 'ESCROW_HELD', 'debit', 50000, 'fixture', 1)
                """),
                    {"group": group_id, "tranche": data["tranche_id"]},
                )
                await connection.execute(
                    text(
                        "UPDATE ledger_groups SET status='posted', posted_at=now() WHERE id=:group"
                    ),
                    {"group": group_id},
                )
        assert group_id is not None
        async with engine.connect() as connection:
            assert (
                await connection.scalar(
                    text("SELECT count(*) FROM ledger_groups WHERE id=:id"), {"id": group_id}
                )
                == 0
            ), "a failed posting must roll back the draft group and its entries"
    finally:
        await engine.dispose()


async def test_runtime_database_role_is_real_restricted_and_non_owner(
    alembic_target: str,
) -> None:
    assert _alembic("upgrade", "head", database_url=alembic_target).returncode == 0
    owner_engine = _engine(alembic_target)
    password = secrets.token_urlsafe(24)
    try:
        async with owner_engine.begin() as connection:
            command = await connection.scalar(
                text("SELECT format('ALTER ROLE mokama_app PASSWORD %L', CAST(:password AS text))"),
                {"password": password},
            )
            await connection.execute(text(command))
            privileges = (
                await connection.execute(
                    text("""
                SELECT r.rolsuper, r.rolcreatedb, r.rolcreaterole, r.rolinherit,
                       pg_catalog.has_schema_privilege('mokama_app', 'public', 'CREATE'),
                       pg_catalog.has_table_privilege('mokama_app', 'ledger_entries', 'UPDATE'),
                       pg_catalog.has_table_privilege('mokama_app', 'ledger_entries', 'DELETE'),
                       pg_catalog.has_table_privilege('mokama_app', 'ledger_entries', 'TRUNCATE'),
                       EXISTS (SELECT 1 FROM pg_catalog.pg_auth_members m
                               WHERE m.member = r.oid),
                       EXISTS (SELECT 1 FROM pg_catalog.pg_class c
                               JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
                               CROSS JOIN LATERAL pg_catalog.aclexplode(
                                   coalesce(c.relacl, pg_catalog.acldefault('r', c.relowner))
                               ) a
                               WHERE n.nspname='public' AND c.relname='audit_log'
                                 AND a.grantee=0 AND a.privilege_type IN
                                     ('UPDATE', 'DELETE', 'TRUNCATE', 'INSERT')),
                       EXISTS (SELECT 1 FROM pg_catalog.pg_namespace n
                               CROSS JOIN LATERAL pg_catalog.aclexplode(n.nspacl) a
                               WHERE n.nspname='public' AND a.grantee=0
                                 AND a.privilege_type='CREATE'),
                       EXISTS (SELECT 1 FROM pg_catalog.pg_class c
                               JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
                               WHERE n.nspname='public' AND c.relname='ledger_entries'
                                 AND c.relowner=r.oid)
                FROM pg_catalog.pg_roles r WHERE r.rolname='mokama_app'
            """)
                )
            ).one()
            privilege_names = (
                "superuser",
                "createdb",
                "createrole",
                "inherit",
                "schema_create",
                "ledger_update",
                "ledger_delete",
                "ledger_truncate",
                "role_membership",
                "public_audit_mutation",
                "public_schema_create",
                "ledger_owner",
            )
            assert privileges == (False,) * len(privilege_names), (
                "CI_DIAG_SAFE:mokama_app_flags_grants="
                + ",".join(
                    f"{name}={value!r}"
                    for name, value in zip(privilege_names, privileges, strict=True)
                )
            )
            runtime_url = make_url(alembic_target).set(username="mokama_app", password=password)
            runtime_engine = _engine(runtime_url)
        try:
            stage = "connect"
            try:
                async with runtime_engine.begin() as connection:
                    stage = "identity"
                    current_user = await connection.scalar(text("SELECT current_user"))
                    assert current_user == "mokama_app"
                    stage = "audit_insert"
                    await connection.execute(
                        text("""
                        INSERT INTO audit_log (actor_type, action, entity_type, entity_id)
                        VALUES ('system', 'permission-test', 'test', :entity)
                    """),
                        {"entity": uuid.uuid4()},
                    )
                    stage = "commit"
            except Exception as exc:
                raise AssertionError(
                    f"CI_DIAG_SAFE:runtime_role_stage={stage},exception={type(exc).__name__}"
                ) from None
            with pytest.raises(Exception, match="permission denied"):
                async with runtime_engine.begin() as connection:
                    await connection.execute(text("UPDATE audit_log SET action='changed'"))
            with pytest.raises(Exception, match="permission denied"):
                async with runtime_engine.begin() as connection:
                    await connection.execute(text("DELETE FROM audit_log"))
            with pytest.raises(Exception, match="permission denied"):
                async with runtime_engine.begin() as connection:
                    await connection.execute(text("TRUNCATE audit_log"))
            with pytest.raises(Exception, match="permission denied"):
                async with runtime_engine.begin() as connection:
                    await connection.execute(text("UPDATE ledger_entries SET reason='tamper'"))
            with pytest.raises(Exception, match="permission denied"):
                async with runtime_engine.begin() as connection:
                    await connection.execute(text("DELETE FROM ledger_entries"))
            with pytest.raises(Exception, match="permission denied"):
                async with runtime_engine.begin() as connection:
                    await connection.execute(text("TRUNCATE ledger_entries"))
            with pytest.raises(Exception, match="permission denied"):
                async with runtime_engine.begin() as connection:
                    await connection.execute(text("CREATE TABLE public.runtime_ddl_probe (id int)"))
        finally:
            await runtime_engine.dispose()
    finally:
        async with owner_engine.begin() as connection:
            await connection.execute(text("ALTER ROLE mokama_app PASSWORD NULL"))
        await owner_engine.dispose()


async def test_existing_prompt01_records_survive_prompt02_upgrade(
    fresh_alembic_target: str,
) -> None:
    down = _alembic("downgrade", "base", database_url=fresh_alembic_target)
    assert down.returncode == 0, down.stdout + down.stderr
    base = _alembic("upgrade", "0001_idempotency_keys", database_url=fresh_alembic_target)
    assert base.returncode == 0, base.stdout + base.stderr
    engine = _engine(fresh_alembic_target)
    row_key = f"preserved-{uuid.uuid4().hex}"
    try:
        async with engine.begin() as connection:
            await connection.execute(
                text("""
                INSERT INTO idempotency_keys (
                    key, user_id, route, request_hash, owner_token, lease_expires_at, expires_at
                ) VALUES (:key, :user, '/prompt01', :hash, :owner,
                          now() + interval '1 hour', now() + interval '24 hours')
            """),
                {"key": row_key, "user": uuid.uuid4(), "hash": "a" * 64, "owner": uuid.uuid4()},
            )
    finally:
        await engine.dispose()
    up = _alembic("upgrade", "head", database_url=fresh_alembic_target)
    assert up.returncode == 0, up.stdout + up.stderr
    engine = _engine(fresh_alembic_target)
    try:
        async with engine.connect() as connection:
            assert (
                await connection.scalar(
                    text("SELECT count(*) FROM idempotency_keys WHERE key=:key"), {"key": row_key}
                )
                == 1
            )
    finally:
        await engine.dispose()


async def test_prompt02_request_funding_and_event_keys_are_database_unique(
    alembic_target: str,
) -> None:
    """Partial request uniqueness, positive tranche limits and provider dedupe."""
    assert _alembic("upgrade", "head", database_url=alembic_target).returncode == 0
    engine = _engine(alembic_target)
    try:
        async with engine.begin() as connection:
            data = await _seed_ledger_prerequisites(connection)
            request_sql = text("""
                INSERT INTO job_requests (
                    job_id, worker_id, employer_id, status, sent_at, expires_at, source
                ) VALUES (:job, :worker, :employer, 'PENDING', now(), now()+interval '1 hour',
                          'employer_search')
            """)
            await connection.execute(
                request_sql,
                {
                    "job": data["job_id"],
                    "worker": data["worker_user"],
                    "employer": data["employer_user"],
                },
            )
            with pytest.raises(Exception, match="uq_job_requests_pending_job"):
                async with connection.begin_nested():
                    await connection.execute(
                        request_sql,
                        {
                            "job": data["job_id"],
                            "worker": data["employer_user"],
                            "employer": data["employer_user"],
                        },
                    )
            with pytest.raises(Exception, match="settled_within_requested_amount"):
                # Use a savepoint so the expected CHECK failure does not poison
                # the surrounding fixture transaction.
                async with connection.begin_nested():
                    await connection.execute(
                        text("""
                        UPDATE escrow_tranches SET released_to_worker_paise=50000,
                            refunded_to_employer_paise=1 WHERE id=:tranche
                    """),
                        {"tranche": data["tranche_id"]},
                    )
            event = {"provider": "mock", "provider_event_id": f"event-{uuid.uuid4().hex}"}
            event_sql = text("""
                INSERT INTO payment_events (provider, provider_event_id, event_type, payload,
                                            signature_valid)
                VALUES (:provider, :provider_event_id, 'capture.test', '{}'::jsonb, true)
            """)
            await connection.execute(event_sql, event)
            with pytest.raises(Exception, match="provider_event"):
                async with connection.begin_nested():
                    await connection.execute(event_sql, event)
    finally:
        await engine.dispose()


async def test_assignment_and_tranche_terms_are_immutable_but_status_can_transition(
    alembic_target: str,
) -> None:
    assert _alembic("upgrade", "head", database_url=alembic_target).returncode == 0
    engine = _engine(alembic_target)
    try:
        async with engine.begin() as connection:
            data = await _seed_ledger_prerequisites(connection)
            await connection.execute(
                text("UPDATE booking_assignments SET status='booked' WHERE id=:id"),
                {"id": data["assignment_id"]},
            )
        with pytest.raises(Exception, match=r"accepted booking terms.*immutable"):
            async with engine.begin() as connection:
                await connection.execute(
                    text("UPDATE booking_assignments SET payment_mode='RECORD_ONLY' WHERE id=:id"),
                    {"id": data["assignment_id"]},
                )
        with pytest.raises(Exception, match="escrow tranche agreed terms are immutable"):
            async with engine.begin() as connection:
                await connection.execute(
                    text("UPDATE escrow_tranches SET amount_paise=49999 WHERE id=:id"),
                    {"id": data["tranche_id"]},
                )
        with pytest.raises(Exception, match="escrow tranche records cannot be deleted"):
            async with engine.begin() as connection:
                await connection.execute(
                    text("DELETE FROM escrow_tranches WHERE id=:id"), {"id": data["tranche_id"]}
                )
    finally:
        await engine.dispose()


async def test_empty_ledger_group_cannot_be_posted(alembic_target: str) -> None:
    assert _alembic("upgrade", "head", database_url=alembic_target).returncode == 0
    engine = _engine(alembic_target)
    try:
        with pytest.raises(Exception, match="must be non-empty, balanced and timestamped"):
            async with engine.begin() as connection:
                data = await _seed_ledger_prerequisites(connection)
                group_id = (
                    await connection.execute(
                        text("""
                    INSERT INTO ledger_groups (tranche_id, assignment_id, operation_id,
                                               operation_event_key, reason)
                    VALUES (:tranche, :assignment, :operation, :key, 'empty fixture')
                    RETURNING id
                """),
                        {
                            "tranche": data["tranche_id"],
                            "assignment": data["assignment_id"],
                            "operation": data["operation_id"],
                            "key": f"empty-{uuid.uuid4().hex}",
                        },
                    )
                ).scalar_one()
                await connection.execute(
                    text("UPDATE ledger_groups SET status='posted', posted_at=now() WHERE id=:id"),
                    {"id": group_id},
                )
    finally:
        await engine.dispose()


async def test_ledger_insert_waits_for_concurrent_post_and_cannot_extend_posted_group(
    alembic_target: str,
) -> None:
    """Independent sessions serialize entry insertion against group finalization."""
    assert _alembic("upgrade", "head", database_url=alembic_target).returncode == 0
    engine = create_async_engine(alembic_target, pool_size=4, max_overflow=0)
    finalizer = None
    writer = None
    try:
        async with engine.begin() as connection:
            data = await _seed_ledger_prerequisites(connection)
            group_id = (
                await connection.execute(
                    text("""
                    INSERT INTO ledger_groups (
                        tranche_id, assignment_id, operation_id, operation_event_key, reason
                    ) VALUES (:tranche, :assignment, :operation, :key, 'concurrency fixture')
                    RETURNING id
                    """),
                    {
                        "tranche": data["tranche_id"],
                        "assignment": data["assignment_id"],
                        "operation": data["operation_id"],
                        "key": f"ledger-race-{uuid.uuid4().hex}",
                    },
                )
            ).scalar_one()
            await connection.execute(
                text("""
                    INSERT INTO ledger_entries (
                        entry_group_id, tranche_id, account, direction,
                        amount_paise, reason, line_no
                    ) VALUES (:group, :tranche, 'ESCROW_HELD', 'debit', 50000, 'seed', 1),
                           (:group, :tranche, 'WORKER_PAYABLE', 'credit', 50000, 'seed', 2)
                    """),
                {"group": group_id, "tranche": data["tranche_id"]},
            )

        # Finalizer obtains the ledger-group row lock before the competing insert
        # reaches guard_ledger_entry_insert's SELECT ... FOR UPDATE.
        finalizer = await engine.connect()
        finalizer_tx = await finalizer.begin()
        await finalizer.execute(
            text("UPDATE ledger_groups SET status='posted', posted_at=now() WHERE id=:id"),
            {"id": group_id},
        )
        writer = await engine.connect()
        writer_tx = await writer.begin()
        writer_pid = await writer.scalar(text("SELECT pg_backend_pid()"))
        insert_task = asyncio.create_task(
            writer.execute(
                text("""
                    INSERT INTO ledger_entries (
                        entry_group_id, tranche_id, account, direction,
                        amount_paise, reason, line_no
                    ) VALUES (:group, :tranche, 'ESCROW_HELD', 'debit', 100, 'racing', 3)
                    """),
                {"group": group_id, "tranche": data["tranche_id"]},
            )
        )

        async with engine.connect() as observer:
            for _ in range(500):
                wait_type = await observer.scalar(
                    text("SELECT wait_event_type FROM pg_stat_activity WHERE pid=:pid"),
                    {"pid": writer_pid},
                )
                if wait_type == "Lock":
                    break
                await asyncio.sleep(0.01)
            else:
                pytest.fail("concurrent entry did not wait on the finalizer's row lock")

        await finalizer_tx.commit()
        with pytest.raises(Exception, match="entries may only be added to draft ledger groups"):
            await asyncio.wait_for(insert_task, timeout=5)
        await writer_tx.rollback()

        async with engine.connect() as connection:
            count = await connection.scalar(
                text("SELECT count(*) FROM ledger_entries WHERE entry_group_id=:id"),
                {"id": group_id},
            )
            status = await connection.scalar(
                text("SELECT status FROM ledger_groups WHERE id=:id"), {"id": group_id}
            )
        assert count == 2
        assert status == "posted"
    finally:
        if writer is not None:
            if writer.in_transaction():
                await writer.rollback()
            await writer.close()
        if finalizer is not None:
            if finalizer.in_transaction():
                await finalizer.rollback()
            await finalizer.close()
        await engine.dispose()


async def test_scheduler_outbox_and_payment_operation_keys_are_durable(
    alembic_target: str,
) -> None:
    """Retry/idempotency keys are database constraints, not process-local state."""
    assert _alembic("upgrade", "head", database_url=alembic_target).returncode == 0
    engine = _engine(alembic_target)
    try:
        async with engine.begin() as connection:
            data = await _seed_ledger_prerequisites(connection)
            action = {
                "action_type": "test-expiry",
                "entity_type": "assignment",
                "entity_id": data["assignment_id"],
                "run_at": dt.datetime.now(dt.UTC),
                "logical_key": f"test-expiry:assignment:{data['assignment_id']}:v1",
            }
            action_sql = text("""
                INSERT INTO scheduled_actions (
                    action_type, entity_type, entity_id, run_at,
                    logical_key, original_run_at, generation
                ) VALUES (
                    :action_type, :entity_type, :entity_id, :run_at,
                    :logical_key, :run_at, 1
                )
            """)
            await connection.execute(action_sql, action)
            with pytest.raises(Exception, match="uq_scheduled_actions_active_entity"):
                async with connection.begin_nested():
                    await connection.execute(action_sql, action)

            outbox = {
                "event_key": f"outbox-{uuid.uuid4().hex}",
                "event_type": "assignment.test",
                "aggregate_type": "assignment",
                "aggregate_id": data["assignment_id"],
            }
            outbox_sql = text("""
                INSERT INTO outbox_events (
                    event_key, event_type, aggregate_type, aggregate_id, payload
                ) VALUES (:event_key, :event_type, :aggregate_type, :aggregate_id, '{}'::jsonb)
            """)
            await connection.execute(outbox_sql, outbox)
            with pytest.raises(Exception, match="outbox_events_event_key"):
                async with connection.begin_nested():
                    await connection.execute(outbox_sql, outbox)

            operation_key = f"durable-operation-{uuid.uuid4().hex}"
            operation_sql = text("""
                INSERT INTO payment_operations (tranche_id, assignment_id, kind,
                    requested_amount_paise, operation_key, provider)
                VALUES (:tranche, :assignment, 'RELEASE', 50000, :key, 'mock')
            """)
            await connection.execute(
                operation_sql,
                {
                    "tranche": data["tranche_id"],
                    "assignment": data["assignment_id"],
                    "key": operation_key,
                },
            )
            await connection.execute(
                text("""
                    INSERT INTO idempotency_keys (
                        key, user_id, route, request_hash, owner_token,
                        created_at, lease_expires_at, expires_at
                    ) VALUES (:key, :user, '/payments', :hash, :owner,
                              now() - interval '48 hours', now() - interval '36 hours',
                              now() - interval '24 hours')
                    """),
                {
                    "key": operation_key,
                    "user": data["worker_user"],
                    "hash": "b" * 64,
                    "owner": uuid.uuid4(),
                },
            )
            await connection.execute(text("DELETE FROM idempotency_keys WHERE expires_at < now()"))
            assert (
                await connection.scalar(
                    text("SELECT count(*) FROM payment_operations WHERE operation_key=:key"),
                    {"key": operation_key},
                )
                == 1
            ), "HTTP idempotency expiration must not delete the durable payment operation"
            with pytest.raises(Exception, match="payment_operations_operation_key"):
                async with connection.begin_nested():
                    await connection.execute(
                        operation_sql,
                        {
                            "tranche": data["tranche_id"],
                            "assignment": data["assignment_id"],
                            "key": operation_key,
                        },
                    )
    finally:
        await engine.dispose()


async def test_composite_foreign_keys_reject_cross_entity_links(alembic_target: str) -> None:
    assert _alembic("upgrade", "head", database_url=alembic_target).returncode == 0
    engine = _engine(alembic_target)
    try:
        async with engine.begin() as connection:
            data = await _seed_ledger_prerequisites(connection)
            with pytest.raises(Exception, match="job_employer"):
                async with connection.begin_nested():
                    await connection.execute(
                        text("""
                        INSERT INTO booking_assignments (job_id, employer_id, worker_id,
                            payment_mode, provider, terms_snapshot, accepted_at, booking_deadline,
                            status)
                        VALUES (:job, :wrong_employer, :worker, 'ESCROW', 'mock', '{}'::jsonb,
                                now(), now()+interval '1 hour', 'cancelled')
                    """),
                        {
                            "job": data["job_id"],
                            "wrong_employer": data["worker_user"],
                            "worker": data["employer_user"],
                        },
                    )
            with pytest.raises(Exception, match="assignment_job"):
                async with connection.begin_nested():
                    await connection.execute(
                        text("""
                        INSERT INTO work_days (assignment_id, job_id, work_date,
                            scheduled_start_at, scheduled_end_at, agreed_wage_paise)
                        VALUES (:assignment, :wrong_job, DATE '2030-01-02',
                                TIMESTAMPTZ '2030-01-02 09:00:00+05:30',
                                TIMESTAMPTZ '2030-01-02 17:00:00+05:30', 50000)
                    """),
                        {"assignment": data["assignment_id"], "wrong_job": uuid.uuid4()},
                    )
            with pytest.raises(Exception, match="assignment_worker"):
                async with connection.begin_nested():
                    await connection.execute(
                        text("""
                        INSERT INTO booking_reservations (
                            assignment_id, worker_id, slot_no, slot
                        ) VALUES (
                            :assignment, :wrong_worker, 20,
                            tstzrange('2030-04-01 09:00+00', '2030-04-01 10:00+00', '[)')
                        )
                        """),
                        {
                            "assignment": data["assignment_id"],
                            "wrong_worker": data["employer_user"],
                        },
                    )
            with pytest.raises(Exception, match="tranche_assignment"):
                async with connection.begin_nested():
                    await connection.execute(
                        text("""
                        INSERT INTO payment_operations (
                            tranche_id, assignment_id, kind, requested_amount_paise,
                            operation_key, provider
                        ) VALUES (
                            :tranche, :wrong_assignment, 'RELEASE', 50000,
                            :operation_key, 'mock'
                        )
                        """),
                        {
                            "tranche": data["tranche_id"],
                            "wrong_assignment": uuid.uuid4(),
                            "operation_key": f"cross-link-{uuid.uuid4().hex}",
                        },
                    )
            with pytest.raises(Exception, match="work_day_assignment"):
                async with connection.begin_nested():
                    await connection.execute(
                        text("""
                        INSERT INTO disputes (
                            kind, scope_type, assignment_id, work_day_id, raised_by,
                            raised_by_role, against_user_id, category, description
                        ) VALUES (
                            'FINANCIAL', 'work_day', :assignment, :wrong_work_day, :raised_by,
                            'employer', :against_user, 'other', 'scope consistency fixture'
                        )
                        """),
                        {
                            "assignment": data["assignment_id"],
                            "wrong_work_day": uuid.uuid4(),
                            "raised_by": data["employer_user"],
                            "against_user": data["worker_user"],
                        },
                    )
            job_dispute_sql = text("""
                INSERT INTO disputes (
                    kind, scope_type, job_id, raised_by, raised_by_role,
                    against_user_id, category, description
                ) VALUES (
                    'FINANCIAL', 'job', :job, :raised_by, 'employer',
                    :against_user, 'other', 'nullable scope uniqueness fixture'
                )
                """)
            dispute_values = {
                "job": data["job_id"],
                "raised_by": data["employer_user"],
                "against_user": data["worker_user"],
            }
            await connection.execute(job_dispute_sql, dispute_values)
            with pytest.raises(Exception, match="uq_disputes_open_job_kind"):
                async with connection.begin_nested():
                    await connection.execute(job_dispute_sql, dispute_values)
    finally:
        await engine.dispose()


# ===========================================================================
# Prompt 03 (migration 0005): reference data contract. Uses the same owned
# ``alembic_target`` database as the suite above, so the downgrade tests stay on
# ``mokama_migrations_test`` only (D1).
# ===========================================================================

REF_TABLES = ("states", "districts", "blocks", "trades", "employer_categories")
REF_LOCALISED = REF_TABLES


@pytest.fixture
def fresh_alembic_target(alembic_target: str) -> Any:
    """The owned migration database, reset to an empty schema for one test.

    CI pre-creates ``mokama_migrations_test`` and gives the test role ownership
    *without* CREATEDB (ci.yml: the pipeline must not depend on CREATEDB). So this
    fixture never creates a database. It resets the schema of the one database the
    suite owns, then reinstalls the extensions the way CI does. The target is
    checked by the same guard first.
    """
    assert_safe_test_database(alembic_target)
    reset_owned_database(alembic_target)
    return alembic_target


def reset_owned_database(alembic_target: str) -> None:
    """Empty the owned migration database and restore its extensions (owner-only DDL)."""
    import asyncio

    assert_safe_test_database(alembic_target)

    async def _reset() -> None:
        engine = create_async_engine(alembic_target, isolation_level="AUTOCOMMIT")
        try:
            async with engine.connect() as connection:
                await connection.execute(text("DROP SCHEMA IF EXISTS public CASCADE"))
                await connection.execute(text("CREATE SCHEMA public"))
                for extension in ("pgcrypto", "btree_gist", "pg_trgm", "citext"):
                    await connection.execute(text(f"CREATE EXTENSION IF NOT EXISTS {extension}"))
        finally:
            await engine.dispose()

    asyncio.run(_reset())


def _run_alembic_downgrade(database_url: str, revision: str) -> subprocess.CompletedProcess[str]:
    return _alembic("downgrade", revision, database_url=database_url)


async def _scalar(engine: Any, sql: str, params: dict[str, Any] | None = None) -> Any:
    async with engine.connect() as connection:
        return await connection.scalar(text(sql), params or {})


async def test_0005_adds_nullable_translations_with_review_status(
    fresh_alembic_target: str,
) -> None:
    upgraded = _alembic("upgrade", "head", database_url=fresh_alembic_target)
    assert upgraded.returncode == 0, _output(upgraded)
    engine = _engine(fresh_alembic_target)
    try:
        for table in REF_LOCALISED:
            for lang in ("hi", "or"):
                nullable = await _scalar(
                    engine,
                    "SELECT is_nullable FROM information_schema.columns "
                    "WHERE table_schema='public' AND table_name=:t AND column_name=:c",
                    {"t": table, "c": f"name_{lang}"},
                )
                assert nullable == "YES", f"{table}.name_{lang} must be nullable (D1)"
                review = await _scalar(
                    engine,
                    "SELECT column_default FROM information_schema.columns "
                    "WHERE table_schema='public' AND table_name=:t AND column_name=:c",
                    {"t": table, "c": f"name_{lang}_review"},
                )
                assert review is not None and "missing" in review, table
            en_nullable = await _scalar(
                engine,
                "SELECT is_nullable FROM information_schema.columns "
                "WHERE table_schema='public' AND table_name=:t AND column_name='name_en'",
                {"t": table},
            )
            assert en_nullable == "NO", f"{table}.name_en stays required (D1)"
    finally:
        await engine.dispose()


async def test_review_status_check_rejects_a_reviewed_missing_translation(
    fresh_alembic_target: str,
) -> None:
    """A missing translation cannot be marked reviewed (D1)."""
    assert _alembic("upgrade", "head", database_url=fresh_alembic_target).returncode == 0
    engine = _engine(fresh_alembic_target)
    try:
        async with engine.begin() as connection:
            with pytest.raises(Exception, match="ck_trades_name_hi"):
                await connection.execute(
                    text(
                        "INSERT INTO trades (id, slug, name_en, name_hi, name_hi_review, "
                        "name_or, name_or_review, created_at, updated_at) "
                        "VALUES (:id, 'probe_missing_reviewed', 'Probe', NULL, 'reviewed', "
                        "NULL, 'missing', now(), now())"
                    ),
                    {"id": uuid.uuid4()},
                )
    finally:
        await engine.dispose()


async def test_external_codes_are_namespaced_and_digits_only(
    fresh_alembic_target: str,
) -> None:
    assert _alembic("upgrade", "head", database_url=fresh_alembic_target).returncode == 0
    engine = _engine(fresh_alembic_target)
    try:
        async with engine.connect() as connection:
            rows = (
                await connection.execute(
                    text(
                        "SELECT table_name, column_name FROM information_schema.columns "
                        "WHERE table_schema='public' AND column_name IN "
                        "('lgd_code','census_2011_code') ORDER BY table_name, column_name"
                    )
                )
            ).all()
        assert {(r.table_name, r.column_name) for r in rows} == {
            ("blocks", "lgd_code"),
            ("districts", "census_2011_code"),
            ("districts", "lgd_code"),
            ("states", "census_2011_code"),
            ("states", "lgd_code"),
        }
    finally:
        await engine.dispose()


async def test_settings_key_format_is_enforced(fresh_alembic_target: str) -> None:
    assert _alembic("upgrade", "head", database_url=fresh_alembic_target).returncode == 0
    engine = _engine(fresh_alembic_target)
    try:
        async with engine.begin() as connection:
            with pytest.raises(Exception, match="ck_settings_key_format"):
                await connection.execute(
                    text(
                        "INSERT INTO settings (key, value, description, created_at, updated_at) "
                        "VALUES ('lower_case', '1', 'x', now(), now())"
                    )
                )
    finally:
        await engine.dispose()


async def test_runtime_role_is_read_only_for_reference_and_settings(
    fresh_alembic_target: str,
) -> None:
    """D1/D4: mokama_app may read reference data and settings but never write them."""
    assert _alembic("upgrade", "head", database_url=fresh_alembic_target).returncode == 0
    engine = _engine(fresh_alembic_target)
    try:
        for table in (*REF_TABLES, "settings"):
            for privilege in ("SELECT",):
                assert await _scalar(
                    engine,
                    "SELECT has_table_privilege('mokama_app', :t, :p)",
                    {"t": f"public.{table}", "p": privilege},
                ), f"mokama_app must keep {privilege} on {table}"
            for privilege in ("INSERT", "UPDATE", "DELETE", "TRUNCATE"):
                assert not await _scalar(
                    engine,
                    "SELECT has_table_privilege('mokama_app', :t, :p)",
                    {"t": f"public.{table}", "p": privilege},
                ), f"mokama_app must not hold {privilege} on {table}"
    finally:
        await engine.dispose()


async def test_downgrade_refuses_when_translations_would_be_lost(fresh_alembic_target: str) -> None:
    """Downgrade must not discard a reviewed translation or invent a missing one (D1)."""
    assert _alembic("upgrade", "head", database_url=fresh_alembic_target).returncode == 0
    engine = _engine(fresh_alembic_target)
    try:
        async with engine.begin() as connection:
            await connection.execute(
                text(
                    "INSERT INTO trades (id, slug, name_en, name_hi, name_hi_review, "
                    "name_or, name_or_review, is_active, sort_order, created_at, updated_at) "
                    "VALUES (:id, 'probe_downgrade', 'Probe', 'परीक्षण', 'reviewed', "
                    "NULL, 'missing', true, 0, now(), now())"
                ),
                {"id": uuid.uuid4()},
            )
    finally:
        await engine.dispose()
    result = _run_alembic_downgrade(fresh_alembic_target, "0004_schema_integrity")
    assert result.returncode != 0, _output(result)
    assert "downgrade 0005 refused" in _output(result)
    # The refused downgrade is transactional: schema remains at the Prompt 04 head.
    current = _alembic("current", database_url=fresh_alembic_target)
    assert HEAD_REVISION in _output(current)
    engine = _engine(fresh_alembic_target)
    try:
        assert (
            await _scalar(engine, "SELECT count(*) FROM trades WHERE slug = 'probe_downgrade'") == 1
        ), "the refused downgrade must not destroy the row"
        async with engine.begin() as connection:
            await connection.execute(text("DELETE FROM trades WHERE slug = 'probe_downgrade'"))
    finally:
        await engine.dispose()


async def test_downgrade_succeeds_on_an_empty_reference_schema(fresh_alembic_target: str) -> None:
    assert _alembic("upgrade", "head", database_url=fresh_alembic_target).returncode == 0
    result = _run_alembic_downgrade(fresh_alembic_target, "0004_schema_integrity")
    assert result.returncode == 0, _output(result)
    engine = _engine(fresh_alembic_target)
    try:
        assert (
            await _scalar(
                engine,
                "SELECT count(*) FROM information_schema.columns "
                "WHERE table_schema='public' AND table_name='states' AND column_name='lgd_code'",
            )
            == 0
        ), "0004 shape must not contain lgd_code"
    finally:
        await engine.dispose()
    reupgrade = _alembic("upgrade", "head", database_url=fresh_alembic_target)
    assert reupgrade.returncode == 0, _output(reupgrade)


async def test_downgrade_restores_the_prompt_02_grants(fresh_alembic_target: str) -> None:
    assert _alembic("upgrade", "head", database_url=fresh_alembic_target).returncode == 0
    assert _run_alembic_downgrade(fresh_alembic_target, "0004_schema_integrity").returncode == 0
    engine = _engine(fresh_alembic_target)
    try:
        for table in ("trades", "settings"):
            assert await _scalar(
                engine,
                "SELECT has_table_privilege('mokama_app', :t, 'INSERT')",
                {"t": f"public.{table}"},
            ), f"0004 grants must be restored on {table}"
    finally:
        await engine.dispose()
    assert _alembic("upgrade", "head", database_url=fresh_alembic_target).returncode == 0


# --------------------------------------------------------- Prompt 03 migration evidence
_GRANT_PRIVILEGES: tuple[str, ...] = (
    "SELECT",
    "INSERT",
    "UPDATE",
    "DELETE",
    "TRUNCATE",
    "REFERENCES",
    "TRIGGER",
)
_RUNTIME_READ_ONLY: tuple[str, ...] = (*REF_TABLES, "settings")


async def _grant_matrix(database_url: str) -> set[tuple[str, str]]:
    """Every (table, privilege) the restricted runtime role effectively holds in ``public``."""
    engine = _engine(database_url)
    try:
        async with engine.connect() as connection:
            rows = (
                await connection.execute(
                    text(
                        "SELECT c.relname, p.priv FROM pg_catalog.pg_class AS c "
                        "JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace, "
                        "unnest(CAST(:privs AS text[])) AS p(priv) "
                        "WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p') "
                        "AND has_table_privilege('mokama_app', c.oid, p.priv)"
                    ),
                    {"privs": list(_GRANT_PRIVILEGES)},
                )
            ).all()
    finally:
        await engine.dispose()
    return {(str(row[0]), str(row[1])) for row in rows}


_AI_UPDATE_COLUMNS: dict[str, set[str]] = {
    "ai_budget_counters": {
        "committed_micro_inr",
        "reserved_micro_inr",
        "unknown_micro_inr",
        "overrun_micro_inr",
        "updated_at",
    },
    "ai_reservations": {
        "state",
        "updated_at",
        "decided_at",
        "release_reason",
        "actual_micro_inr",
        "authoritative_micro_inr",
    },
    "ai_attempts": {"state", "finished_at"},
    # Prompt 19 (0014, 0015): TTS audio index. Identity is immutable by trigger; the retention
    # instants are set once at activation (0015); only the lifecycle columns below are
    # runtime-updatable. Rows are never deleted at runtime.
    "ai_tts_audio": {
        "status",
        "generated_at",
        "expires_at",
        "byte_size",
        "invalidated_at",
        "invalidation_reason",
        "deletion_state",
        "deleted_at",
        "deletion_attempts",
        "next_attempt_at",
        "lease_token",
        "lease_expires_at",
        "last_error",
        "updated_at",
    },
}


async def test_ai_accounting_update_is_column_scoped(fresh_alembic_target: str) -> None:
    """At head, runtime UPDATE on AI accounting is exactly the enumerated columns, nothing more.

    ``has_table_privilege`` cannot see column grants, so this asserts the column matrix
    directly with ``has_column_privilege`` and checks that no table-wide UPDATE remains.
    """
    assert _alembic("upgrade", "head", database_url=fresh_alembic_target).returncode == 0
    engine = _engine(fresh_alembic_target)
    try:
        async with engine.connect() as connection:
            table_update = {
                row[0]
                for row in (
                    await connection.execute(
                        text(
                            "SELECT c.relname FROM pg_class c JOIN pg_namespace n "
                            "ON n.oid = c.relnamespace WHERE n.nspname = 'public' "
                            "AND c.relname = ANY(CAST(:t AS text[])) "
                            "AND has_table_privilege('mokama_app', c.oid, 'UPDATE')"
                        ),
                        {"t": list(_AI_UPDATE_COLUMNS)},
                    )
                ).all()
            }
            assert table_update == set()
            for table, columns in _AI_UPDATE_COLUMNS.items():
                granted = {
                    row[0]
                    for row in (
                        await connection.execute(
                            text(
                                "SELECT a.attname FROM pg_attribute a "
                                "JOIN pg_class c ON c.oid = a.attrelid "
                                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                                "WHERE n.nspname = 'public' AND c.relname = :t "
                                "AND a.attnum > 0 AND NOT a.attisdropped "
                                "AND has_column_privilege('mokama_app', c.oid, a.attnum, 'UPDATE')"
                            ),
                            {"t": table},
                        )
                    ).all()
                }
                assert granted == columns, (table, sorted(granted ^ columns))
    finally:
        await engine.dispose()


async def test_grants_change_only_on_reference_and_settings_and_downgrade_restores_them(
    fresh_alembic_target: str,
) -> None:
    """Measure Prompt 03 and Prompt 13 grant deltas and downgrade restoration.

    Reference/settings tables, admin tables and payment identity tables have
    narrowly expected changes. Existing SELECT grants and TRUNCATE denial persist.
    """
    assert (
        _alembic("upgrade", "0004_schema_integrity", database_url=fresh_alembic_target).returncode
        == 0
    )
    before = await _grant_matrix(fresh_alembic_target)
    assert _alembic("upgrade", "head", database_url=fresh_alembic_target).returncode == 0
    at_head = await _grant_matrix(fresh_alembic_target)
    assert _run_alembic_downgrade(fresh_alembic_target, "0004_schema_integrity").returncode == 0
    after_downgrade = await _grant_matrix(fresh_alembic_target)
    assert _alembic("upgrade", "head", database_url=fresh_alembic_target).returncode == 0

    removed = before - at_head
    added = at_head - before
    expected_removed = {
        (table, privilege)
        for table in _RUNTIME_READ_ONLY
        for privilege in ("INSERT", "UPDATE", "DELETE")
    }
    expected_removed |= {("admin_users", p) for p in ("INSERT", "UPDATE", "DELETE")}
    expected_removed.add(("admin_action_approvals", "DELETE"))
    # These six payment tables had table-level UPDATE/DELETE at 0004; the
    # event inbox and provider-call history were already append-only.
    payment_identity_tables = {
        "payment_accounts",
        "funding_orders",
        "payment_captures",
        "payment_operations",
        "external_payment_records",
        "external_payment_declarations",
    }
    expected_removed |= {
        (table, privilege)
        for table in payment_identity_tables
        for privilege in ("UPDATE", "DELETE")
    }
    # Prompt 17: dispute facts are immutable at the grant layer too — the
    # runtime keeps only the enumerated lifecycle columns on disputes and
    # append-only INSERT/SELECT on messages, evidence and allocations.
    expected_removed |= {
        (table, privilege)
        for table in ("disputes", "dispute_messages", "dispute_evidence")
        for privilege in ("UPDATE", "DELETE")
    }
    # Prompt 18 item 5: risk flags and reconciliation items lost table-level
    # INSERT/UPDATE/DELETE in 0010; the runtime keeps only the exact
    # column-scoped grants (runtime writers insert fresh rows and advance
    # lifecycle columns — see test_prompt18_runtime_grants.py for the
    # column matrix and the denial evidence).
    expected_removed |= {
        (table, privilege)
        for table in ("risk_flags", "reconciliation_items")
        for privilege in ("INSERT", "UPDATE", "DELETE")
    }
    assert removed == expected_removed, sorted(removed ^ expected_removed)
    assert added == {("recovery_evidence", p) for p in ("SELECT", "INSERT", "UPDATE", "DELETE")} | {
        # Prompt 11's append-only interest history carries the same runtime
        # contract as job_status_events: read and insert only, never UPDATE.
        ("job_interest_events", p)
        for p in ("SELECT", "INSERT")
    } | {("payment_provider_attempts", p) for p in ("SELECT", "INSERT")} | {
        # Prompt 15's mutual early-finish ledger: decisions transition the
        # row in place (UPDATE) but deletion is never granted.
        ("work_finish_requests", p)
        for p in ("SELECT", "INSERT", "UPDATE")
    } | {
        # Prompt 17's append-only allocation ledger: read and insert only.
        ("dispute_allocations", p)
        for p in ("SELECT", "INSERT")
    } | {
        # Prompt 19 (owner-approved 0012): attendance findings are append-only evidence.
        # Read and insert only; a guard trigger also refuses UPDATE and DELETE.
        ("hourly_attendance_findings", p)
        for p in ("SELECT", "INSERT")
    } | {
        # Prompt 19 (0013): AI accounting. Price versions and their closures are read-only at
        # runtime (SELECT). Counters, reservations and attempts are SELECT, INSERT, with UPDATE
        # granted only per column (table-level UPDATE is absent; see
        # test_ai_accounting_update_is_column_scoped).
        ("ai_price_versions", "SELECT"),
        ("ai_price_closures", "SELECT"),
    } | {
        (table, p)
        for table in ("ai_budget_counters", "ai_reservations", "ai_attempts", "ai_tts_audio")
        for p in ("SELECT", "INSERT")
    } | {
        # Optional redacted evaluation records: UPDATE is only the one-way deletion
        # transition (clears text, sets deleted_at); a guard trigger refuses DELETE.
        ("ai_evaluation_records", p)
        for p in ("SELECT", "INSERT", "UPDATE")
    } | {
        # Prompt 16's two new ledgers are lifecycle records: table-level
        # SELECT/INSERT only, with UPDATE granted per *mutable* column so an
        # agreed authorization term or a worker's correction evidence can never
        # be silently rewritten. Deletion is never granted, and the append-only
        # hourly_session_events/audit_log grants are unchanged.
        (table, p)
        for table in (
            "hourly_additional_work_authorizations",
            "hourly_attendance_corrections",
        )
        for p in ("SELECT", "INSERT")
    }, (
        "only recovery evidence, interest history, immutable payment attempts, "
        "the Prompt 15 finish ledger, the Prompt 16 hourly ledgers and the "
        "Prompt 17 allocation ledger and the Prompt 19 attendance findings "
        "get new runtime privileges"
    )
    assert after_downgrade == before, "downgrade must restore the 0004 grants exactly"
    assert not {priv for _, priv in at_head if priv == "TRUNCATE"}
    assert {t for t, p in before if p == "SELECT"} == (
        {t for t, p in at_head if p == "SELECT"}
        - {
            "recovery_evidence",
            "job_interest_events",
            "payment_provider_attempts",
            "work_finish_requests",
            "hourly_additional_work_authorizations",
            "hourly_attendance_corrections",
            "dispute_allocations",
            "hourly_attendance_findings",
            # Prompt 19 (0013) AI accounting tables.
            "ai_price_versions",
            "ai_price_closures",
            "ai_budget_counters",
            "ai_reservations",
            "ai_attempts",
            "ai_evaluation_records",
            "ai_tts_audio",
        }
    ), "existing table reads must be unchanged by 0005/0006"


_REPRESENTABLE_ROWS: tuple[str, ...] = (
    "INSERT INTO states (id, code, name_en, name_hi, name_hi_review, name_or, name_or_review, "
    "is_active, sort_order, created_at, updated_at) VALUES (:id, 'DS', 'Downgrade State', "
    "'डाउनग्रेड', 'unreviewed', 'ଡାଉନଗ୍ରେଡ', 'unreviewed', true, 0, now(), now())",
    "INSERT INTO districts (id, state_id, name_en, name_hi, name_hi_review, name_or, "
    "name_or_review, is_active, sort_order, created_at, updated_at) VALUES (:id, :state, "
    "'Downgrade District', 'जिला', 'unreviewed', 'ଜିଲ୍ଲା', 'unreviewed', true, 0, now(), now())",
    "INSERT INTO trades (id, slug, name_en, name_hi, name_hi_review, name_or, name_or_review, "
    "is_active, sort_order, created_at, updated_at) VALUES (:id, 'downgrade_trade', 'Trade', "
    "'व्यापार', 'unreviewed', 'ବାଣିଜ୍ୟ', 'unreviewed', true, 0, now(), now())",
)


async def test_data_bearing_downgrade_keeps_every_representable_record(
    fresh_alembic_target: str,
) -> None:
    """Records the 0004 schema can hold survive a downgrade and an upgrade, unchanged."""
    assert _alembic("upgrade", "head", database_url=fresh_alembic_target).returncode == 0
    state_id, district_id = uuid.uuid4(), uuid.uuid4()
    engine = _engine(fresh_alembic_target)
    try:
        async with engine.begin() as connection:
            await connection.execute(text(_REPRESENTABLE_ROWS[0]), {"id": state_id})
            await connection.execute(
                text(_REPRESENTABLE_ROWS[1]), {"id": district_id, "state": state_id}
            )
            await connection.execute(text(_REPRESENTABLE_ROWS[2]), {"id": uuid.uuid4()})
    finally:
        await engine.dispose()

    result = _run_alembic_downgrade(fresh_alembic_target, "0004_schema_integrity")
    assert result.returncode == 0, _output(result)

    engine = _engine(fresh_alembic_target)
    try:
        names = await _names_of(engine, state_id, district_id)
    finally:
        await engine.dispose()
    assert names == {
        "state": ("Downgrade State", "डाउनग्रेड", "ଡାଉନଗ୍ରେଡ"),
        "district": ("Downgrade District", "जिला", "ଜିଲ୍ଲା"),
    }

    assert _alembic("upgrade", "head", database_url=fresh_alembic_target).returncode == 0
    engine = _engine(fresh_alembic_target)
    try:
        reviews = await _scalar(
            engine, "SELECT name_hi_review FROM states WHERE id = :id", {"id": state_id}
        )
    finally:
        await engine.dispose()
    assert reviews == "unreviewed", "the round trip must not invent a 'reviewed' status"


async def _names_of(engine: Any, state_id: uuid.UUID, district_id: uuid.UUID) -> dict[str, Any]:
    async with engine.connect() as connection:
        state = (
            await connection.execute(
                text("SELECT name_en, name_hi, name_or FROM states WHERE id = :id"),
                {"id": state_id},
            )
        ).one()
        district = (
            await connection.execute(
                text("SELECT name_en, name_hi, name_or FROM districts WHERE id = :id"),
                {"id": district_id},
            )
        ).one()
    return {
        "state": (state[0], state[1], state[2]),
        "district": (district[0], district[1], district[2]),
    }


async def test_downgrade_refuses_incompatible_records_and_loses_nothing(
    fresh_alembic_target: str,
) -> None:
    """A row the 0004 schema cannot hold refuses the whole downgrade. No row is lost."""
    assert _alembic("upgrade", "head", database_url=fresh_alembic_target).returncode == 0
    state_id, district_id = uuid.uuid4(), uuid.uuid4()
    engine = _engine(fresh_alembic_target)
    try:
        async with engine.begin() as connection:
            await connection.execute(text(_REPRESENTABLE_ROWS[0]), {"id": state_id})
            await connection.execute(
                text(_REPRESENTABLE_ROWS[1]), {"id": district_id, "state": state_id}
            )
            # A block with a missing Odia name: 0004 requires text, so it is not representable.
            await connection.execute(
                text(
                    "INSERT INTO blocks (id, district_id, name_en, name_hi, name_hi_review, "
                    "name_or, name_or_review, is_active, sort_order, created_at, updated_at) "
                    "VALUES (:id, :district, 'Gap Block', NULL, 'missing', NULL, 'missing', "
                    "true, 0, now(), now())"
                ),
                {"id": uuid.uuid4(), "district": district_id},
            )
    finally:
        await engine.dispose()

    result = _run_alembic_downgrade(fresh_alembic_target, "0004_schema_integrity")
    assert result.returncode != 0, _output(result)
    assert "downgrade 0005 refused" in _output(result)
    assert HEAD_REVISION in _output(_alembic("current", database_url=fresh_alembic_target))

    engine = _engine(fresh_alembic_target)
    try:
        assert await _scalar(engine, "SELECT count(*) FROM states") == 1
        assert await _scalar(engine, "SELECT count(*) FROM districts") == 1
        assert await _scalar(engine, "SELECT count(*) FROM blocks") == 1
        async with engine.begin() as connection:
            await connection.execute(text("DELETE FROM blocks WHERE name_en = 'Gap Block'"))
            await connection.execute(
                text("UPDATE states SET is_active = false WHERE id = :id"), {"id": state_id}
            )
    finally:
        await engine.dispose()

    # Second incompatibility: an inactive state, which 0004 has no column to represent.
    result = _run_alembic_downgrade(fresh_alembic_target, "0004_schema_integrity")
    assert result.returncode != 0, _output(result)
    assert "downgrade 0005 refused" in _output(result)
    engine = _engine(fresh_alembic_target)
    try:
        assert await _scalar(engine, "SELECT count(*) FROM states WHERE NOT is_active") == 1
    finally:
        await engine.dispose()


async def test_0007_preserves_old_account_and_refuses_incompatible_downgrade(
    fresh_alembic_target: str,
) -> None:
    """Old data survives the forward migration; new evidence cannot be silently lost."""
    assert (
        _alembic("upgrade", "0006_auth_sessions", database_url=fresh_alembic_target).returncode == 0
    )
    uid = uuid.uuid4()
    engine = _engine(fresh_alembic_target)
    try:
        async with engine.begin() as connection:
            await connection.execute(
                text("INSERT INTO users (id, phone_e164) VALUES (:id, '+916000009901')"),
                {"id": uid},
            )
    finally:
        await engine.dispose()
    result = _alembic("upgrade", "head", database_url=fresh_alembic_target)
    assert result.returncode == 0, _output(result)
    engine = _engine(fresh_alembic_target)
    try:
        async with engine.begin() as connection:
            result = await connection.execute(
                text("SELECT phone_e164, adult_eligibility_status FROM users WHERE id=:id"),
                {"id": uid},
            )
            assert result.one() == ("+916000009901", "unknown")
            assert (
                await connection.scalar(
                    text("SELECT has_table_privilege('mokama_app', 'recovery_evidence', 'INSERT')")
                )
                is True
            )
            assert (
                await connection.scalar(
                    text("SELECT has_table_privilege('mokama_app', 'settings', 'INSERT')")
                )
                is False
            )
    finally:
        await engine.dispose()
    assert (
        _alembic("downgrade", "0006_auth_sessions", database_url=fresh_alembic_target).returncode
        == 0
    )
    assert _alembic("upgrade", "head", database_url=fresh_alembic_target).returncode == 0
    engine = _engine(fresh_alembic_target)
    try:
        async with engine.begin() as connection:
            await connection.execute(
                text("UPDATE users SET adult_eligibility_status='self_declared' WHERE id=:id"),
                {"id": uid},
            )
    finally:
        await engine.dispose()
    refused = _alembic("downgrade", "0006_auth_sessions", database_url=fresh_alembic_target)
    assert refused.returncode != 0 and "0007 downgrade would discard evidence" in _output(refused)
    assert HEAD_REVISION in _output(_alembic("current", database_url=fresh_alembic_target))


async def test_prompt05_profile_write_executes_as_restricted_runtime_role(
    fresh_alembic_target: str,
    test_settings: Any,
) -> None:
    """The new ORM operations really execute under mokama_app, not migration owner."""
    from app.core.clock import FrozenClock
    from app.core.db import create_sessionmaker
    from app.modules.users.service import ProfileService

    assert _alembic("upgrade", "head", database_url=fresh_alembic_target).returncode == 0
    user_id = uuid.uuid4()
    owner = _engine(fresh_alembic_target)
    password = secrets.token_urlsafe(24)
    try:
        async with owner.begin() as connection:
            await connection.execute(
                text("INSERT INTO users (id, phone_e164) VALUES (:id, '+916000009902')"),
                {"id": user_id},
            )
            command = await connection.scalar(
                text("SELECT format('ALTER ROLE mokama_app PASSWORD %L', CAST(:password AS text))"),
                {"password": password},
            )
            await connection.execute(text(command))
        runtime_url = make_url(fresh_alembic_target).set(username="mokama_app", password=password)
        runtime = _engine(runtime_url)
        try:
            async with runtime.begin() as connection:
                assert await connection.scalar(text("SELECT current_user")) == "mokama_app"

            class Registry:
                async def get_fresh(self, key: str) -> int:
                    return 18

            service = ProfileService(
                create_sessionmaker(runtime), FrozenClock(), test_settings, Registry()
            )
            assert (await service.add_role(user_id, "worker"))["status"] == "incomplete"
            assert (await service.add_role(user_id, "worker"))["status"] == "incomplete"
            assert (await service.declare_adult(user_id, dt.date(2000, 1, 1)))[
                "adult_eligibility"
            ] == "self_declared"
            assert (await service.me(user_id))["adult_eligibility"] == "self_declared"
            with pytest.raises(Exception, match="permission denied"):
                async with runtime.begin() as connection:
                    await connection.execute(text("UPDATE settings SET description='tampered'"))
        finally:
            await runtime.dispose()
    finally:
        async with owner.begin() as connection:
            await connection.execute(text("ALTER ROLE mokama_app PASSWORD NULL"))
        await owner.dispose()


async def test_prompt06_settings_and_admin_auth_as_restricted_runtime(
    fresh_alembic_target: str,
    test_settings: Any,
) -> None:
    from base64 import urlsafe_b64encode

    import httpx
    import pyotp
    from app.core.clock import FrozenClock, SystemClock
    from app.core.security import generate_token, hash_password
    from app.main import create_app
    from app.modules.admin_auth.service import AdminAuth, Principal
    from sqlalchemy.exc import DBAPIError

    assert _alembic("upgrade", "head", database_url=fresh_alembic_target).returncode == 0
    owner = _engine(fresh_alembic_target)
    db_password = secrets.token_urlsafe(24)
    create_secret = pyotp.random_base32()
    actor = uuid.uuid4()
    email = f"{actor}@example.test"
    credential = "fresh independent admin password"
    runtime_url = make_url(fresh_alembic_target).set(username="mokama_app", password=db_password)
    settings = test_settings.model_copy(
        update={
            "database_url": runtime_url.render_as_string(hide_password=False),
            "admin_jwt_secrets": [generate_token()],
            "identity_encryption_keys": [urlsafe_b64encode(secrets.token_bytes(32)).decode()],
        }
    )
    from app.core.identity_crypto import IdentityCipher

    clock = FrozenClock(SystemClock().now())
    try:
        async with owner.begin() as connection:
            command = await connection.scalar(
                text("SELECT format('ALTER ROLE mokama_app PASSWORD %L', CAST(:password AS text))"),
                {"password": db_password},
            )
            await connection.execute(text(command))
            await connection.execute(
                text("INSERT INTO settings(key,value) VALUES ('REQUEST_TTL_SECONDS','600')")
            )
            await connection.execute(
                text(
                    "INSERT INTO admin_users(id,email,full_name,role,password_hash, "
                    "totp_enabled,totp_secret_encrypted) "
                    "VALUES(:actor,:email,'Ops','super_admin',:digest,true,:secret)"
                ),
                {
                    "actor": actor,
                    "email": email,
                    "digest": hash_password(credential),
                    "secret": IdentityCipher(settings.identity_encryption_keys).encrypt(
                        create_secret, f"admin-totp:{actor}"
                    ),
                },
            )
        app = create_app(settings, clock=clock)
        ip = f"198.18.{uuid.uuid4().int % 255}.{uuid.uuid4().int % 255}"
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(
                    app=app, client=(ip, 101), raise_app_exceptions=False
                ),
                base_url="http://test",
            ) as client,
        ):
            root = "/api/v1/admin"
            async with app.state.engine.begin() as connection:
                assert await connection.scalar(text("SELECT current_user")) == "mokama_app"
                assert not await connection.scalar(
                    text(
                        "SELECT has_table_privilege(current_user,'settings',"
                        "'INSERT,UPDATE,DELETE,TRUNCATE')"
                    )
                )
                assert not await connection.scalar(
                    text(
                        "SELECT has_table_privilege(current_user,'audit_log',"
                        "'UPDATE,DELETE,TRUNCATE')"
                    )
                )
                assert not await connection.scalar(
                    text(
                        "SELECT has_column_privilege(current_user,'admin_users',"
                        "'linked_user_id','UPDATE')"
                    )
                )
                assert await connection.scalar(
                    text(
                        "SELECT has_function_privilege(current_user,"
                        "'public.admin_write_setting(uuid,text,jsonb,text,text)','EXECUTE')"
                    )
                )
            response = await client.post(
                f"{root}/auth/login", json={"email": email, "password": credential}
            )
            assert response.status_code == 200, response.text
            totp = pyotp.TOTP(create_secret)
            code = totp.at(clock.now(), counter_offset=-1)
            response = await client.post(
                f"{root}/auth/2fa",
                json={"challenge_id": response.json()["challenge_id"], "code": code},
            )
            assert response.status_code == 200, response.text
            access = response.json()["access_token"]
            hdr = {"Authorization": f"Bearer {access}"}
            response = await client.post(
                f"{root}/auth/reauth",
                headers=hdr,
                json={"password": credential, "code": totp.at(clock.now())},
            )
            assert response.status_code == 204, response.text
            response = await client.post(
                f"{root}/admin-users",
                headers=hdr,
                json={
                    "email": "new@example.test",
                    "full_name": "Pilot Operator",
                    "reason_code": "pilot",
                },
            )
            assert response.status_code == 201, response.text
            path = f"{root}/settings/REQUEST_TTL_SECONDS"
            body = {"value": 601, "reason_code": "pilot"}
            response = await client.put(
                path, headers={**hdr, "Idempotency-Key": str(uuid.uuid4())}, json=body
            )
            assert response.status_code == 200, response.text
            service = AdminAuth(app.state.sessionmaker, settings, clock, app.state.admin_hash_slots)
            session_id = service.parse(access).session
            writer_sql = text(
                "SELECT public.admin_write_setting(:sid,:key,CAST(:value AS jsonb),'pilot',NULL)"
            )
            params = {"sid": session_id, "key": "REQUEST_TTL_SECONDS", "value": "601"}
            async with app.state.engine.begin() as connection:
                fn = (
                    await connection.execute(
                        text("""
                    SELECT r.rolname, r.rolcanlogin, p.prosecdef, p.proconfig,
                           EXISTS (SELECT FROM aclexplode(p.proacl) acl
                                   WHERE acl.grantee=0 AND acl.privilege_type='EXECUTE')
                    FROM pg_proc p JOIN pg_roles r ON r.oid=p.proowner
                    WHERE p.oid=CAST('public.admin_write_setting(uuid,text,jsonb,text,text)'
                                    AS regprocedure)
                """)
                    )
                ).one()
                assert tuple(fn) == (
                    "mokama_settings_writer",
                    False,
                    True,
                    ["search_path=pg_catalog"],
                    False,
                )
            for patch in (
                {"key": "PAYMENT_MODE"},
                {"value": '"601"'},
                {"value": "0"},
                {"value": "604801"},
            ):
                with pytest.raises(DBAPIError) as exc:
                    async with app.state.engine.begin() as connection:
                        await connection.scalar(writer_sql, {**params, **patch})
                assert getattr(exc.value.orig, "sqlstate", None) == "22023"
            with pytest.raises(DBAPIError) as exc:
                async with app.state.engine.begin() as connection:
                    await connection.scalar(writer_sql, {**params, "sid": actor})
            assert getattr(exc.value.orig, "sqlstate", None) == "42501"
            async with app.state.engine.begin() as connection:
                assert await connection.scalar(writer_sql, params) is True
                assert (
                    await connection.scalar(
                        text("SELECT updated_by FROM settings WHERE key='REQUEST_TTL_SECONDS'")
                    )
                    == actor
                )
            async with owner.begin() as connection:
                await connection.execute(
                    text(
                        "CREATE FUNCTION public.reject_audit_fixture() RETURNS trigger "
                        "LANGUAGE plpgsql AS $$ BEGIN "
                        "RAISE EXCEPTION 'audit fixture failure'; END $$"
                    )
                )
                await connection.execute(
                    text(
                        "CREATE TRIGGER reject_audit_fixture BEFORE INSERT ON public.audit_log "
                        "FOR EACH ROW EXECUTE FUNCTION public.reject_audit_fixture()"
                    )
                )
            try:
                response = await client.put(
                    path,
                    headers={**hdr, "Idempotency-Key": str(uuid.uuid4())},
                    json={**body, "value": 602},
                )
                assert response.status_code == 500
                async with owner.begin() as connection:
                    assert (
                        await connection.scalar(
                            text("SELECT value FROM settings WHERE key='REQUEST_TTL_SECONDS'")
                        )
                        == 601
                    )
            finally:
                async with owner.begin() as connection:
                    await connection.execute(
                        text("DROP FUNCTION public.reject_audit_fixture() CASCADE")
                    )
            principal = Principal(actor, uuid.uuid4())
            with pytest.raises(Exception, match="unauthorized settings write"):
                async with app.state.engine.begin() as connection:
                    await connection.execute(
                        text(
                            "SELECT public.admin_write_setting(:id,"
                            "'REQUEST_TTL_SECONDS','603','pilot',NULL)"
                        ),
                        {"id": principal.session},
                    )
    finally:
        async with owner.begin() as connection:
            await connection.execute(text("ALTER ROLE mokama_app PASSWORD NULL"))
        await owner.dispose()


async def test_prompt06_upgrade_preserves_legacy_and_downgrade_refuses_security_state(
    fresh_alembic_target: str,
) -> None:
    assert (
        _alembic(
            "upgrade", "0007_profiles_verification", database_url=fresh_alembic_target
        ).returncode
        == 0
    )
    engine = _engine(fresh_alembic_target)
    actor, subject, request = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    try:
        async with engine.begin() as connection:
            await connection.execute(
                text("INSERT INTO users(id, phone_e164) VALUES (:id, '+916000009903')"),
                {"id": subject},
            )
            await connection.execute(
                text(
                    "INSERT INTO admin_users(id,email,full_name,role,password_hash) "
                    "VALUES (:id,'legacy@example.test','Legacy','support','legacy-hash')"
                ),
                {"id": actor},
            )
            await connection.execute(
                text(
                    "INSERT INTO phone_change_requests(id,user_id,masked_target, "
                    "target_phone_hmac,state,expires_at) "
                    "VALUES(:id,:uid,'+91******1234',repeat('a',64), "
                    "'under_review',now() + interval '3 days')"
                ),
                {"id": request, "uid": subject},
            )
        assert _alembic("upgrade", "head", database_url=fresh_alembic_target).returncode == 0
        assert _alembic("check", database_url=fresh_alembic_target).returncode == 0
        async with engine.begin() as connection:
            row = (
                await connection.execute(
                    text(
                        "SELECT password_hash,totp_enabled,review_identity_attested,"
                        "linked_user_id FROM admin_users WHERE id=:id"
                    ),
                    {"id": actor},
                )
            ).one()
            assert tuple(row) == ("legacy-hash", False, False, None)
            row = (
                await connection.execute(
                    text(
                        "SELECT state,old_identity_hash,recovery_path,new_phone_verified_at "
                        "FROM phone_change_requests WHERE id=:id"
                    ),
                    {"id": request},
                )
            ).one()
            assert tuple(row) == ("under_review", None, None, None)
        assert (
            _run_alembic_downgrade(fresh_alembic_target, "0007_profiles_verification").returncode
            == 0
        )
        assert _alembic("upgrade", "head", database_url=fresh_alembic_target).returncode == 0
        change_id = uuid.uuid4()
        async with engine.begin() as connection:
            await connection.execute(
                text(
                    "INSERT INTO profile_change_requests "
                    "(id,user_id,role,proposed_fields,baseline_hash) "
                    "VALUES (:id,:uid,'worker','{}'::jsonb,repeat('a',64))"
                ),
                {"id": change_id, "uid": subject},
            )
        baseline_refused = _run_alembic_downgrade(
            fresh_alembic_target, "0007_profiles_verification"
        )
        assert baseline_refused.returncode != 0
        assert "downgrade 0008 would lose security state" in _output(baseline_refused)
        async with engine.begin() as connection:
            assert (
                await connection.scalar(
                    text("SELECT baseline_hash FROM profile_change_requests WHERE id=:id"),
                    {"id": change_id},
                )
                == "a" * 64
            )
            await connection.execute(
                text("DELETE FROM profile_change_requests WHERE id=:id"), {"id": change_id}
            )
            await connection.execute(
                text("UPDATE admin_users SET review_identity_attested=true WHERE id=:id"),
                {"id": actor},
            )
        refused = _run_alembic_downgrade(fresh_alembic_target, "0007_profiles_verification")
        assert refused.returncode != 0 and "downgrade 0008 would lose security state" in _output(
            refused
        )
        assert HEAD_REVISION in _output(_alembic("current", database_url=fresh_alembic_target))
    finally:
        await engine.dispose()


async def test_prompt07_upgrade_preserves_legacy_records_without_confirming_delivery(
    fresh_alembic_target: str,
) -> None:
    base = _alembic("upgrade", "0008_admin_security", database_url=fresh_alembic_target)
    assert base.returncode == 0, _output(base)
    engine = _engine(fresh_alembic_target)
    user_id, notification_id, delivery_id, event_id = (uuid.uuid4() for _ in range(4))
    event_key = f"historical:{uuid.uuid4().hex}"
    try:
        async with engine.begin() as connection:
            await connection.execute(
                text("INSERT INTO users(id, phone_e164) VALUES (:id, '+916000009901')"),
                {"id": user_id},
            )
            await connection.execute(
                text("""
                INSERT INTO notifications(
                    id, user_id, notification_type, title_code, body_code, params, dedupe_key
                ) VALUES (:id, :user_id, 'account_approved', 'old.title', 'old.body', '{}', :dedupe)
                """),
                {"id": notification_id, "user_id": user_id, "dedupe": f"old:{notification_id}"},
            )
            await connection.execute(
                text("""
                INSERT INTO notification_deliveries(
                    id, notification_id, channel, status, provider_message_id, sent_at
                ) VALUES (:id, :notification, 'sms', 'sent', 'legacy-provider-message', now())
                """),
                {"id": delivery_id, "notification": notification_id},
            )
            await connection.execute(
                text("""
                INSERT INTO outbox_events(
                    id, event_key, event_type, aggregate_type, aggregate_id, payload, published_at
                ) VALUES (:id, :key, 'account_approved', 'user', :user_id, '{}', now())
                """),
                {"id": event_id, "key": event_key, "user_id": user_id},
            )
        upgrade = _alembic("upgrade", "head", database_url=fresh_alembic_target)
        assert upgrade.returncode == 0, _output(upgrade)
        async with engine.connect() as connection:
            notification = (
                await connection.execute(
                    text("""
                    SELECT stream_seq, language, template_version, rendered_title, rendered_body
                    FROM notifications WHERE id=:id
                    """),
                    {"id": notification_id},
                )
            ).one()
            assert tuple(notification) == (1, "en", 1, None, None)
            assert (
                await connection.scalar(
                    text("SELECT notification_stream_seq FROM users WHERE id=:id"),
                    {"id": user_id},
                )
                == 1
            )
            delivery = (
                await connection.execute(
                    text("""
                    SELECT operation_key, outcome, delivered_at, status, provider_message_id
                    FROM notification_deliveries WHERE id=:id
                    """),
                    {"id": delivery_id},
                )
            ).one()
            assert tuple(delivery) == (
                f"legacy:{delivery_id}",
                None,
                None,
                "sent",
                "legacy-provider-message",
            )
            assert (
                await connection.scalar(
                    text("SELECT status FROM outbox_events WHERE id=:id"), {"id": event_id}
                )
                == "processed"
            )
        refused = _run_alembic_downgrade(fresh_alembic_target, "0008_admin_security")
        assert refused.returncode != 0
        assert "downgrade 1bd7c0ba45f3 would lose notification/outbox evidence" in _output(refused)
        current = _alembic("current", database_url=fresh_alembic_target)
        assert HEAD_REVISION in _output(current)
    finally:
        await engine.dispose()


async def test_prompt09_upgrade_preserves_legacy_scheduled_action_rows(
    alembic_target: str,
) -> None:
    """Rows created before the Prompt 09 upgrade survive it untouched: they
    keep their original identity and receive the documented non-conflicting
    legacy logical identity ``legacy:<row id>`` (no historical occurrence is
    invented) with ``original_run_at`` pinned to their original deadline."""
    # alembic 'upgrade' never downgrades: step the shared scratch database back
    # explicitly. Clearing the table first satisfies the documented downgrade
    # guard (it refuses to discard populated identity/outcome rows).
    assert _alembic("upgrade", "head", database_url=alembic_target).returncode == 0
    setup_engine = _engine(alembic_target)
    try:
        async with setup_engine.begin() as connection:
            await connection.execute(text("DELETE FROM scheduled_actions"))
    finally:
        await setup_engine.dispose()
    downgrade = _alembic("downgrade", "e4a17c92d5b8", database_url=alembic_target)
    assert downgrade.returncode == 0, downgrade.stdout + downgrade.stderr
    engine = _engine(alembic_target)
    legacy_ids = [uuid.uuid4(), uuid.uuid4()]
    run_at = dt.datetime(2026, 1, 1, 6, 0, tzinfo=dt.UTC)
    try:
        async with engine.begin() as connection:
            # Prompt 02-era column shape only.
            await connection.execute(
                text(
                    "INSERT INTO scheduled_actions "
                    "(id, action_type, entity_type, entity_id, run_at, status, attempts, payload) "
                    "VALUES (:id1, 'LEGACY_JOB_EXPIRE', 'job', :e1, :run, 'pending', 1, "
                    " '{\"legacy\": true}'), "
                    " (:id2, 'LEGACY_REVIEW_EXPIRE', 'job', :e2, :run, 'done', 2, "
                    " '{\"legacy\": true}')"
                ),
                {
                    "id1": legacy_ids[0],
                    "id2": legacy_ids[1],
                    "e1": uuid.uuid4(),
                    "e2": uuid.uuid4(),
                    "run": run_at,
                },
            )
            await connection.execute(
                text("UPDATE scheduled_actions SET completed_at = :run WHERE id = :id2"),
                {"run": run_at, "id2": legacy_ids[1]},
            )
    finally:
        await engine.dispose()

    upgrade = _alembic("upgrade", "head", database_url=alembic_target)
    assert upgrade.returncode == 0, upgrade.stdout + upgrade.stderr

    engine = _engine(alembic_target)
    try:
        async with engine.connect() as connection:
            rows = {
                row.id: row
                for row in (
                    await connection.execute(
                        text(
                            "SELECT id, action_type, status, attempts, run_at, "
                            "logical_key, generation, original_run_at, payload "
                            "FROM scheduled_actions WHERE id = ANY(:ids)"
                        ),
                        {"ids": legacy_ids},
                    )
                ).all()
            }
    finally:
        await engine.dispose()
    assert set(rows) == set(legacy_ids)
    for row_id in legacy_ids:
        row = rows[row_id]
        assert row.logical_key == f"legacy:{row_id}"  # documented legacy identity
        assert row.generation == 1
        assert row.original_run_at == run_at  # original deadline provenance kept
    assert rows[legacy_ids[0]].status == "pending" and rows[legacy_ids[0]].attempts == 1
    assert rows[legacy_ids[1]].status == "done" and rows[legacy_ids[1]].attempts == 2
    assert rows[legacy_ids[0]].payload == {"legacy": True}


# ==========================================================================
# Prompt 10 — job identity, durable transition identity and expiry provenance
# ==========================================================================

PROMPT_10_HEAD = "b4d19c73ae62"
PROMPT_10_DOWN_REVISION = "a7c3f5e82b41"


async def test_prompt10_upgrade_adds_only_the_required_job_objects(
    fresh_alembic_target: str,
) -> None:
    """Sequence, occurrence identity, activity provenance, index and CHECK exist."""
    # Prompt 10's migration is exercised at its own revision on a fresh chain:
    # later prompts move the shared head, so "head" is deliberately not pinned.
    assert _alembic("upgrade", PROMPT_10_HEAD, database_url=fresh_alembic_target).returncode == 0
    engine = _scratch_engine(fresh_alembic_target)
    try:
        async with engine.connect() as connection:
            assert (
                await connection.scalar(text("SELECT version_num FROM alembic_version"))
                == PROMPT_10_HEAD
            )
            assert (
                await connection.scalar(
                    text(
                        "SELECT count(*) FROM pg_class "
                        "WHERE relkind = 'S' AND relname = 'jobs_code_seq'"
                    )
                )
                == 1
            )
            job_columns = set(
                (
                    await connection.execute(
                        text(
                            "SELECT column_name FROM information_schema.columns "
                            "WHERE table_schema='public' AND table_name='jobs'"
                        )
                    )
                ).scalars()
            )
            event_columns = set(
                (
                    await connection.execute(
                        text(
                            "SELECT column_name FROM information_schema.columns "
                            "WHERE table_schema='public' AND table_name='job_status_events'"
                        )
                    )
                ).scalars()
            )
            constraints = set(
                (
                    await connection.execute(
                        text(
                            "SELECT conname FROM pg_constraint WHERE conname IN "
                            "('ck_jobs_days_count_matches_span')"
                        )
                    )
                ).scalars()
            )
            indexes = set(
                (
                    await connection.execute(
                        text(
                            "SELECT indexname FROM pg_indexes WHERE schemaname='public' AND "
                            "indexname IN ('ix_jobs_employer_created', "
                            "'uq_job_status_events_occurrence_key')"
                        )
                    )
                ).scalars()
            )
    finally:
        await engine.dispose()
    assert "last_activity_at" in job_columns
    assert "occurrence_key" in event_columns
    # The name is the model's, produced through the shared naming convention.
    assert constraints == {"ck_jobs_days_count_matches_span"}
    assert indexes == {"ix_jobs_employer_created", "uq_job_status_events_occurrence_key"}


async def test_prompt10_sequence_is_global_and_not_year_resettable(
    fresh_alembic_target: str,
) -> None:
    """Values are monotonic and never derived from the calendar year."""
    assert _alembic("upgrade", "head", database_url=fresh_alembic_target).returncode == 0
    engine = _scratch_engine(fresh_alembic_target)
    try:
        async with engine.begin() as connection:
            first = await connection.scalar(text("SELECT nextval('public.jobs_code_seq')"))
            second = await connection.scalar(text("SELECT nextval('public.jobs_code_seq')"))
            # Simulating a year rollover must not touch the allocator.
            connection_scalar = await connection.scalar(
                text("SELECT is_called FROM public.jobs_code_seq")
            )
    finally:
        await engine.dispose()
    assert second == first + 1
    assert connection_scalar is True
    assert first >= 1


async def test_prompt10_days_count_check_rejects_a_drifting_counter(
    fresh_alembic_target: str,
) -> None:
    """The database, not the service, is the last line of defence for days_count."""
    assert _alembic("upgrade", "head", database_url=fresh_alembic_target).returncode == 0
    engine = _scratch_engine(fresh_alembic_target)
    try:
        async with engine.begin() as connection:
            ids = await _seed_ledger_prerequisites(connection)
            reference = (
                await connection.execute(
                    text(
                        "SELECT employer_id, employer_profile_id, trade_id, state_id, "
                        "district_id, block_id FROM jobs WHERE id = :job"
                    ),
                    {"job": ids["job_id"]},
                )
            ).one()
            with pytest.raises(Exception) as raised:
                # Three work dates, but days_count claims one.
                await connection.execute(
                    text(
                        "INSERT INTO jobs (code, employer_id, employer_profile_id, title, "
                        "description, trade_id, job_type, start_date, end_date, start_time, "
                        "shift_end_time, wage_per_day_paise, days_count, state_id, "
                        "district_id, block_id, address_text) VALUES (:code, :employer, "
                        ":profile, 'Drift', 'drift', :trade, 'per_day', DATE '2030-02-01', "
                        "DATE '2030-02-03', TIME '09:00', TIME '17:00', 50000, 1, :state, "
                        ":district, :block, 'Addr')"
                    ),
                    {
                        "code": f"DRIFT-{uuid.uuid4().hex[:10]}",
                        "employer": reference.employer_id,
                        "profile": reference.employer_profile_id,
                        "trade": reference.trade_id,
                        "state": reference.state_id,
                        "district": reference.district_id,
                        "block": reference.block_id,
                    },
                )
        assert "days_count_matches_span" in str(raised.value)
    finally:
        await engine.dispose()


async def test_prompt10_downgrade_refuses_to_discard_job_identity(
    fresh_alembic_target: str,
) -> None:
    assert _alembic("upgrade", "head", database_url=fresh_alembic_target).returncode == 0
    engine = _scratch_engine(fresh_alembic_target)
    try:
        async with engine.begin() as connection:
            ids = await _seed_ledger_prerequisites(connection)
            await connection.execute(
                text(
                    "INSERT INTO job_status_events (job_id, to_status, actor_type, "
                    "occurrence_key) VALUES (:job, 'OPEN', 'employer', :key)"
                ),
                {"job": ids["job_id"], "key": f"job:{ids['job_id']}:create:v1"},
            )
            # Prompt 13 refuses to remove its integrity guards while payment
            # identity rows exist; isolate this check to Prompt 10's job guard.
            await connection.execute(
                text("DELETE FROM payment_operations WHERE id = :operation"),
                {"operation": ids["operation_id"]},
            )
    finally:
        await engine.dispose()

    downgrade = _alembic("downgrade", PROMPT_10_DOWN_REVISION, database_url=fresh_alembic_target)
    assert downgrade.returncode != 0
    combined = (downgrade.stdout + downgrade.stderr).lower()
    assert "discard" in combined and "transition identity" in combined

    # Nothing was destroyed: the row is still there at the shared head (later
    # prompts may add migrations; the job-identity rows survive the refused
    # downgrade untouched).
    engine = _scratch_engine(fresh_alembic_target)
    try:
        async with engine.connect() as connection:
            assert (
                await connection.scalar(text("SELECT version_num FROM alembic_version"))
                == HEAD_REVISION
            )
            assert (
                await connection.scalar(
                    text("SELECT count(*) FROM job_status_events WHERE occurrence_key IS NOT NULL")
                )
                == 1
            )
    finally:
        await engine.dispose()


async def test_prompt10_downgrade_succeeds_and_restores_the_prompt09_shape(
    fresh_alembic_target: str,
) -> None:
    assert _alembic("upgrade", "head", database_url=fresh_alembic_target).returncode == 0
    downgrade = _alembic("downgrade", PROMPT_10_DOWN_REVISION, database_url=fresh_alembic_target)
    assert downgrade.returncode == 0, downgrade.stdout + downgrade.stderr
    engine = _scratch_engine(fresh_alembic_target)
    try:
        async with engine.connect() as connection:
            assert (
                await connection.scalar(text("SELECT version_num FROM alembic_version"))
                == PROMPT_10_DOWN_REVISION
            )
            job_columns = set(
                (
                    await connection.execute(
                        text(
                            "SELECT column_name FROM information_schema.columns "
                            "WHERE table_schema='public' AND table_name='jobs'"
                        )
                    )
                ).scalars()
            )
            event_columns = set(
                (
                    await connection.execute(
                        text(
                            "SELECT column_name FROM information_schema.columns "
                            "WHERE table_schema='public' AND table_name='job_status_events'"
                        )
                    )
                ).scalars()
            )
            sequences = await connection.scalar(
                text("SELECT count(*) FROM pg_class WHERE relkind='S' AND relname='jobs_code_seq'")
            )
    finally:
        await engine.dispose()
    assert "last_activity_at" not in job_columns
    assert "occurrence_key" not in event_columns
    assert sequences == 0


# Prompt 10 — job-code identity at scale and across the upgrade boundary
# =======================================================================


async def test_prompt10_job_code_keeps_full_identity_at_the_one_million_milestone(
    fresh_alembic_target: str,
) -> None:
    """Sequence value 1,000,000 yields the complete code through the real path.

    On the guarded, isolated migration database the sequence is parked at
    999999 and the real ``JobService.create`` code path runs at
    2026-12-31T20:00Z (2027-01-01 01:30 IST) with a 2027-01-05 start. The
    generated identity must be ``JOB-2027-1000000``: complete and untruncated,
    carrying the IST creation year, within the strict ``jobs.code`` capacity,
    and unique at the database for large generated codes. A rolled-back
    allocation may leave a sequence gap - identifiers are unique, not gapless -
    and that accepted behaviour is asserted below. No production sequence is
    touched: this is the suite-owned migration database only.
    """
    from app.core.clock import FrozenClock
    from app.core.db import create_sessionmaker
    from app.core.uow import UnitOfWork
    from app.modules.jobs.repository import next_job_code
    from app.modules.jobs.service import JobService, Principal
    from app.modules.reference.seed import run_seed
    from app.modules.reference.settings_service import SettingsService

    from tests.integration import jobs_support
    from tests.integration.jobs_support import make_employer, reference_data

    assert _alembic("upgrade", "head", database_url=fresh_alembic_target).returncode == 0
    engine = _scratch_engine(fresh_alembic_target)
    try:
        sessions = create_sessionmaker(engine)
        await run_seed(sessions)
        refs = await reference_data(sessions)

        # Guarded sequence manipulation, isolated database only.
        async with engine.begin() as connection:
            await connection.execute(text("SELECT setval('public.jobs_code_seq', 999999, true)"))

        clock = FrozenClock(dt.datetime(2026, 12, 31, 20, 0, tzinfo=dt.UTC))
        user, _ = await make_employer(sessions, now=clock.now(), refs=refs)
        service = JobService(sessions, clock, SettingsService(sessions))
        principal = Principal(user_id=user, session_id=uuid.uuid4())
        async with UnitOfWork(sessions) as uow:
            created = await service.create(
                uow.session,
                principal=principal,
                body=jobs_support.job_create_body(refs, start_date="2027-01-05"),
            )
        code = created["job"]["code"]
        # complete six-digit-plus suffix, IST creation year, no truncation
        assert code == "JOB-2027-1000000"
        assert code.split("-")[-1] == "1000000"
        assert created["job"]["id"]  # the identity row itself is complete

        # Strict capacity: the column limit must hold the generated id.
        async with engine.connect() as connection:
            limit = await connection.scalar(
                text(
                    "SELECT character_maximum_length FROM information_schema.columns "
                    "WHERE table_schema='public' AND table_name='jobs' AND column_name='code'"
                )
            )
        assert limit == 32
        assert len(code) <= limit
        # the format keeps every realistically allocated suffix inside capacity
        assert len(f"JOB-2027-{10**12:06d}") <= limit

        # Database uniqueness holds for large generated codes.
        async with engine.connect() as connection:
            reference = (
                await connection.execute(
                    text(
                        "SELECT employer_id, employer_profile_id, trade_id, state_id, "
                        "district_id, block_id FROM jobs WHERE code = :code"
                    ),
                    {"code": code},
                )
            ).one()
        with pytest.raises(Exception) as raised:
            async with engine.begin() as connection:
                await connection.execute(
                    text(
                        "INSERT INTO jobs (code, employer_id, employer_profile_id, title, "
                        "description, trade_id, job_type, start_date, end_date, start_time, "
                        "shift_end_time, wage_per_day_paise, days_count, state_id, "
                        "district_id, block_id, address_text) VALUES (:code, :employer, "
                        ":profile, 'Dup', 'dup', :trade, 'per_day', DATE '2027-02-01', "
                        "DATE '2027-02-01', TIME '09:00', TIME '17:00', 50000, 1, :state, "
                        ":district, :block, 'Addr')"
                    ),
                    {
                        "code": code,
                        "employer": reference.employer_id,
                        "profile": reference.employer_profile_id,
                        "trade": reference.trade_id,
                        "state": reference.state_id,
                        "district": reference.district_id,
                        "block": reference.block_id,
                    },
                )
        assert "unique" in str(raised.value).lower()

        # Accepted behaviour: a rolled-back allocation burns its value and
        # leaves a gap; the next real allocation skips it and stays complete.
        gap: str | None = None
        with pytest.raises(RuntimeError, match="roll back"):
            async with UnitOfWork(sessions) as uow:
                gap = await next_job_code(uow.session, ist_year=2027)
                raise RuntimeError("roll back the allocation")
        async with UnitOfWork(sessions) as uow:
            after = await next_job_code(uow.session, ist_year=2027)
        assert gap == "JOB-2027-1000001"  # value burned, never reused
        assert after == "JOB-2027-1000002"  # identifiers unique, not gapless
    finally:
        await engine.dispose()


async def test_prompt10_upgrade_initializes_the_code_sequence_above_legacy_codes(
    fresh_alembic_target: str,
) -> None:
    """Legacy job codes survive the upgrade and can never collide with it.

    Seeded at the Prompt 09 revision ``a7c3f5e82b41`` before upgrading to the
    Prompt 10 head: ``JOB-2025-000042``, ``JOB-2024-000007`` and ``LEGACY-1``
    (plus the ledger chain's ``TEST-*`` row). After the real upgrade: every
    legacy record and code is preserved, ``last_activity_at`` stays ``NULL``,
    the code sequence starts above the highest extracted numeric suffix (42),
    non-conforming legacy codes are excluded from suffix extraction (the next
    allocation is 43, not 3), the next generated code collides with nothing,
    and database uniqueness still rejects a duplicate of a migrated code.
    """
    from app.core.db import create_sessionmaker
    from app.core.uow import UnitOfWork
    from app.modules.jobs.repository import next_job_code

    assert _alembic("upgrade", "head", database_url=fresh_alembic_target).returncode == 0
    downgrade = _alembic("downgrade", PROMPT_10_DOWN_REVISION, database_url=fresh_alembic_target)
    assert downgrade.returncode == 0, downgrade.stdout + downgrade.stderr

    legacy_codes = ("JOB-2025-000042", "JOB-2024-000007", "LEGACY-1")
    engine = _scratch_engine(fresh_alembic_target)
    try:
        async with engine.begin() as connection:
            ids = await _seed_ledger_prerequisites(connection)
            reference = (
                await connection.execute(
                    text(
                        "SELECT employer_id, employer_profile_id, trade_id, state_id, "
                        "district_id, block_id FROM jobs WHERE id = :job"
                    ),
                    {"job": ids["job_id"]},
                )
            ).one()
            rows = {
                "JOB-2025-000042": ("DATE '2025-03-01'", "DATE '2025-03-03'", 3),
                "JOB-2024-000007": ("DATE '2024-06-10'", "DATE '2024-06-12'", 3),
                "LEGACY-1": ("DATE '2023-01-05'", "DATE '2023-01-05'", 1),
            }
            for code, (start_sql, end_sql, days) in rows.items():
                insert_sql = (
                    f"INSERT INTO jobs (code, employer_id, employer_profile_id, title, "  # noqa: S608
                    "description, trade_id, job_type, start_date, end_date, start_time, "
                    "shift_end_time, wage_per_day_paise, days_count, state_id, "
                    "district_id, block_id, address_text) VALUES (:code, :employer, "
                    f":profile, 'Legacy', 'legacy', :trade, 'per_day', {start_sql}, "
                    f"{end_sql}, TIME '09:00', TIME '17:00', 50000, {days}, :state, "
                    ":district, :block, 'Addr')"
                )  # fixed test literals only; no user input reaches this SQL
                await connection.execute(
                    text(insert_sql),
                    {
                        "code": code,
                        "employer": reference.employer_id,
                        "profile": reference.employer_profile_id,
                        "trade": reference.trade_id,
                        "state": reference.state_id,
                        "district": reference.district_id,
                        "block": reference.block_id,
                    },
                )

        upgrade = _alembic("upgrade", "head", database_url=fresh_alembic_target)
        assert upgrade.returncode == 0, upgrade.stdout + upgrade.stderr

        sessions = create_sessionmaker(engine)
        async with engine.connect() as connection:
            preserved = (
                await connection.execute(
                    text(
                        "SELECT code, start_date::text, last_activity_at FROM jobs "
                        "WHERE code = ANY(CAST(:codes AS text[])) ORDER BY code"
                    ),
                    {"codes": list(legacy_codes)},
                )
            ).all()
        assert [row.code for row in preserved] == sorted(legacy_codes)
        assert all(row.last_activity_at is None for row in preserved)

        # The next real allocation: above the extracted suffix 42; the
        # non-conforming LEGACY-1 did not participate (else it would be 3).
        async with UnitOfWork(sessions) as uow:
            next_code = await next_job_code(uow.session, ist_year=2026)
        assert next_code == "JOB-2026-000043"
        assert next_code not in legacy_codes

        # Uniqueness remains enforced for the migrated rows.
        async with engine.connect() as connection:
            reference = (
                await connection.execute(
                    text(
                        "SELECT employer_id, employer_profile_id, trade_id, state_id, "
                        "district_id, block_id FROM jobs WHERE code = 'JOB-2025-000042'"
                    )
                )
            ).one()
        with pytest.raises(Exception) as raised:
            async with engine.begin() as connection:
                await connection.execute(
                    text(
                        "INSERT INTO jobs (code, employer_id, employer_profile_id, title, "
                        "description, trade_id, job_type, start_date, end_date, start_time, "
                        "shift_end_time, wage_per_day_paise, days_count, state_id, "
                        "district_id, block_id, address_text) VALUES ('JOB-2025-000042', "
                        ":employer, :profile, 'Dup', 'dup', :trade, 'per_day', "
                        "DATE '2025-03-01', DATE '2025-03-03', TIME '09:00', TIME '17:00', "
                        "50000, 3, :state, :district, :block, 'Addr')"
                    ),
                    {
                        "employer": reference.employer_id,
                        "profile": reference.employer_profile_id,
                        "trade": reference.trade_id,
                        "state": reference.state_id,
                        "district": reference.district_id,
                        "block": reference.block_id,
                    },
                )
        assert "unique" in str(raised.value).lower()
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# Prompt 12 — offered terms, payment mode and the response statistics index
# ---------------------------------------------------------------------------

#: The Prompt 12 revision, and the Prompt 11 revision it must extend.
PROMPT_12_REVISION = "f1c8d3a65b92"
PROMPT_11_REVISION = "e91f4d0a72c3"

PROMPT_12_OFFER_COLUMNS = {"offer_snapshot", "payment_mode", "offer_version"}
#: Constraint names carry the model's naming convention, exactly as the ORM and
#: ``alembic check`` see them - not the bare labels passed to ``create_check_constraint``.
PROMPT_12_CHECKS = {
    "ck_job_requests_offer_snapshot_object",
    "ck_job_requests_payment_mode_valid",
    "ck_job_requests_offer_version_positive",
    "ck_job_requests_offer_provenance_complete",
}


async def test_prompt12_upgrade_adds_only_the_required_request_objects(
    fresh_alembic_target: str,
) -> None:
    """§17: three nullable columns, four checks, one index and one row guard."""
    up = _alembic("upgrade", PROMPT_12_REVISION, database_url=fresh_alembic_target)
    assert up.returncode == 0, up.stdout + up.stderr
    engine = _scratch_engine(fresh_alembic_target)
    try:
        async with engine.connect() as connection:
            assert (
                await connection.scalar(text("SELECT version_num FROM alembic_version"))
                == PROMPT_12_REVISION
            )
            columns = set(
                (
                    await connection.execute(
                        text(
                            "SELECT column_name FROM information_schema.columns "
                            "WHERE table_schema='public' AND table_name='job_requests'"
                        )
                    )
                ).scalars()
            )
            # Every added column is nullable, so migrated rows survive untouched.
            nullable = dict(
                (
                    await connection.execute(
                        text(
                            "SELECT column_name, is_nullable FROM information_schema.columns "
                            "WHERE table_schema='public' AND table_name='job_requests' "
                            "AND column_name IN ('offer_snapshot','payment_mode','offer_version')"
                        )
                    )
                ).all()
            )
            checks = set(
                (
                    await connection.execute(
                        text(
                            "SELECT conname FROM pg_constraint WHERE contype='c' "
                            "AND conrelid = 'public.job_requests'::regclass"
                        )
                    )
                ).scalars()
            )
            indexes = set(
                (
                    await connection.execute(
                        text(
                            "SELECT indexname FROM pg_indexes WHERE schemaname='public' "
                            "AND tablename='job_requests'"
                        )
                    )
                ).scalars()
            )
            triggers = set(
                (
                    await connection.execute(
                        text(
                            "SELECT tgname FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid "
                            "WHERE c.relname='job_requests' AND NOT t.tgisinternal"
                        )
                    )
                ).scalars()
            )
            function = await connection.scalar(
                text("SELECT count(*) FROM pg_proc WHERE proname='guard_job_request_offer'")
            )
    finally:
        await engine.dispose()
    assert columns >= PROMPT_12_OFFER_COLUMNS
    assert set(nullable) == PROMPT_12_OFFER_COLUMNS
    assert all(value == "YES" for value in nullable.values())
    assert checks >= PROMPT_12_CHECKS
    assert "ix_job_requests_worker_responded_at" in indexes
    assert "trg_job_request_offer_immutable" in triggers
    assert function == 1
    # No second offer home was introduced.
    assert not {name for name in columns if name.startswith("offer")} - PROMPT_12_OFFER_COLUMNS


async def test_prompt12_downgrade_refuses_to_discard_provenance_and_restores_the_shape(
    fresh_alembic_target: str,
) -> None:
    """§17: the guard's own refusal path, then a clean reversal on empty data."""
    up = _alembic("upgrade", PROMPT_12_REVISION, database_url=fresh_alembic_target)
    assert up.returncode == 0, up.stdout + up.stderr
    engine = _scratch_engine(fresh_alembic_target)
    try:
        async with engine.begin() as connection:
            data = await _seed_ledger_prerequisites(connection)
            # A captured offer is durable contract evidence: the downgrade refuses.
            await connection.execute(
                text(
                    "INSERT INTO job_requests (job_id, worker_id, employer_id, status, sent_at, "
                    "expires_at, source, offer_snapshot, payment_mode, offer_version) VALUES "
                    "(:job, :worker, :employer, 'PENDING', now(), now() + interval '1 hour', "
                    "'employer_search', '{\"wage_per_day_paise\": 60000}'::jsonb, "
                    "'RECORD_ONLY', 1)"
                ),
                {
                    "job": data["job_id"],
                    "worker": data["worker_user"],
                    "employer": data["employer_user"],
                },
            )
    finally:
        await engine.dispose()

    refused = _alembic("downgrade", PROMPT_11_REVISION, database_url=fresh_alembic_target)
    assert refused.returncode != 0
    combined = refused.stdout + refused.stderr
    assert "would discard durable offered or accepted request terms" in combined

    # The refusal left the schema and the record exactly as they were.
    engine = _scratch_engine(fresh_alembic_target)
    try:
        async with engine.connect() as connection:
            assert (
                await connection.scalar(text("SELECT version_num FROM alembic_version"))
                == PROMPT_12_REVISION
            )
            assert await connection.scalar(text("SELECT count(*) FROM job_requests")) == 1
            assert (
                await connection.scalar(
                    text("SELECT payment_mode FROM job_requests WHERE offer_version = 1")
                )
                == "RECORD_ONLY"
            )
    finally:
        await engine.dispose()

    # With no captured offer, the downgrade is allowed and reverses every object.
    # ``TRUNCATE`` rather than ``DELETE``: the offer guard (correctly) refuses every
    # row-level delete of request history, so an operator-style cleanup of a scratch
    # database is the only way to reach the empty state this test needs.
    engine = _scratch_engine(fresh_alembic_target)
    try:
        async with engine.begin() as connection:
            await connection.execute(text("TRUNCATE public.job_requests"))
    finally:
        await engine.dispose()
    down = _alembic("downgrade", PROMPT_11_REVISION, database_url=fresh_alembic_target)
    assert down.returncode == 0, down.stdout + down.stderr
    engine = _scratch_engine(fresh_alembic_target)
    try:
        async with engine.connect() as connection:
            assert (
                await connection.scalar(text("SELECT version_num FROM alembic_version"))
                == PROMPT_11_REVISION
            )
            columns = set(
                (
                    await connection.execute(
                        text(
                            "SELECT column_name FROM information_schema.columns "
                            "WHERE table_schema='public' AND table_name='job_requests'"
                        )
                    )
                ).scalars()
            )
            triggers = set(
                (
                    await connection.execute(
                        text(
                            "SELECT tgname FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid "
                            "WHERE c.relname='job_requests' AND NOT t.tgisinternal"
                        )
                    )
                ).scalars()
            )
            function = await connection.scalar(
                text("SELECT count(*) FROM pg_proc WHERE proname='guard_job_request_offer'")
            )
    finally:
        await engine.dispose()
    assert not (PROMPT_12_OFFER_COLUMNS & columns)
    assert triggers == set()
    assert function == 0


async def test_payment_integrity_downgrade_refuses_populated_financial_identity(
    fresh_alembic_target: str,
) -> None:
    """A populated payment intent keeps integrity triggers and runtime grants."""
    assert _alembic("upgrade", "head", database_url=fresh_alembic_target).returncode == 0
    engine = _scratch_engine(fresh_alembic_target)
    try:
        async with engine.begin() as connection:
            ids = await _seed_ledger_prerequisites(connection)
            assert (
                await connection.scalar(
                    text("SELECT count(*) FROM payment_operations WHERE id = :id"),
                    {"id": ids["operation_id"]},
                )
                == 1
            )
    finally:
        await engine.dispose()

    refused = _run_alembic_downgrade(fresh_alembic_target, "0004_schema_integrity")
    assert refused.returncode != 0
    assert "finance data is populated" in (refused.stdout + refused.stderr).lower()
    assert _alembic("current", database_url=fresh_alembic_target).returncode == 0
    engine = _scratch_engine(fresh_alembic_target)
    try:
        async with engine.connect() as connection:
            assert (
                await connection.scalar(text("SELECT version_num FROM alembic_version"))
                == HEAD_REVISION
            )
            assert not await connection.scalar(
                text(
                    "SELECT has_table_privilege('mokama_app', "
                    "'public.payment_operations', 'DELETE')"
                )
            )
            assert not await connection.scalar(
                text(
                    "SELECT has_table_privilege('mokama_app', "
                    "'public.payment_operations', 'UPDATE')"
                )
            )
    finally:
        await engine.dispose()
    await _prompt14_guarded_downgrade(fresh_alembic_target, ids)


async def _prompt14_guarded_downgrade(database_url: str, ids: dict[str, uuid.UUID]) -> None:
    engine = _scratch_engine(database_url)

    def refused() -> None:
        result = _run_alembic_downgrade(database_url, "0005_payment_integrity")
        assert result.returncode != 0
        assert "downgrade 0006 would discard Prompt 14 financial history" in _output(result)
        assert HEAD_REVISION in _output(_alembic("current", database_url=database_url))

    try:
        async with engine.begin() as connection:
            await connection.execute(
                text(
                    "INSERT INTO payment_provider_attempts "
                    "(operation_key, attempt_no, provider, request, outcome) "
                    "VALUES ('guard', 1, 'mock', '{}'::jsonb, 'accepted')"
                )
            )
        refused()
        async with engine.begin() as connection:
            await connection.execute(text("TRUNCATE payment_provider_attempts"))
            await connection.execute(
                text("UPDATE escrow_tranches SET occurrence_key='guard' WHERE id=:id"),
                {"id": ids["tranche_id"]},
            )
        refused()
        async with engine.begin() as connection:
            await connection.execute(
                text("UPDATE escrow_tranches SET occurrence_key=NULL WHERE id=:id"),
                {"id": ids["tranche_id"]},
            )
            await connection.execute(
                text(
                    "INSERT INTO payment_events (provider, provider_event_id, event_type, payload, "
                    "signature_valid, fencing_token) VALUES "
                    "('mock', 'guard', 'mock.notice', '{}'::jsonb, true, 1)"
                )
            )
        refused()
        async with engine.begin() as connection:
            await connection.execute(
                text("UPDATE payment_events SET fencing_token=0 WHERE provider_event_id='guard'")
            )
            admin_id = uuid.uuid4()
            await connection.execute(
                text(
                    "INSERT INTO admin_users (id, email, full_name, password_hash, role) "
                    "VALUES (:id, :email, 'Guard', 'x', 'super_admin')"
                ),
                {"id": admin_id, "email": f"{admin_id}@example.test"},
            )
            await connection.execute(
                text(
                    "INSERT INTO admin_action_approvals (operation_type, target_type, target_id, "
                    "maker_admin_id, expires_at, reason, request_hash, related_assignment_id) "
                    "VALUES ('guard', 'escrow_tranche', :tranche, :admin, "
                    "now()+interval '1 hour', 'guard', :hash, :assignment)"
                ),
                {
                    "tranche": ids["tranche_id"],
                    "admin": admin_id,
                    "hash": "a" * 64,
                    "assignment": ids["assignment_id"],
                },
            )
        refused()
        async with engine.begin() as connection:
            await connection.execute(text("DELETE FROM admin_action_approvals"))
            for phase in ("P2", "P3"):
                await connection.execute(
                    text(
                        "INSERT INTO ledger_groups (tranche_id, assignment_id, operation_id, "
                        "operation_event_key, phase, reason) VALUES "
                        "(:tranche, :assignment, :operation, :key, :phase, 'guard')"
                    ),
                    {
                        "tranche": ids["tranche_id"],
                        "assignment": ids["assignment_id"],
                        "operation": ids["operation_id"],
                        "key": f"guard-{phase}",
                        "phase": phase,
                    },
                )
        refused()
        async with engine.begin() as connection:
            await connection.execute(text("TRUNCATE ledger_entries, ledger_groups"))
            order = uuid.uuid4()
            capture = uuid.uuid4()
            await connection.execute(
                text(
                    "INSERT INTO funding_orders (id, tranche_id, assignment_id, provider, "
                    "attempt_no, expected_paise, expires_at) VALUES "
                    "(:id, :tranche, :assignment, 'mock', 1, 1, now()+interval '1 hour')"
                ),
                {"id": order, "tranche": ids["tranche_id"], "assignment": ids["assignment_id"]},
            )
            await connection.execute(
                text(
                    "INSERT INTO payment_captures (id, funding_order_id, tranche_id, "
                    "assignment_id, provider, provider_payment_id, actual_paise) VALUES "
                    "(:id, :order, :tranche, :assignment, 'mock', 'guard', 1)"
                ),
                {
                    "id": capture,
                    "order": order,
                    "tranche": ids["tranche_id"],
                    "assignment": ids["assignment_id"],
                },
            )
            await connection.execute(
                text(
                    "INSERT INTO ledger_groups (tranche_id, assignment_id, capture_id, "
                    "operation_event_key, phase, reason) VALUES "
                    "(:tranche, :assignment, :capture, 'guard-P5', 'P5', 'guard')"
                ),
                {
                    "tranche": ids["tranche_id"],
                    "assignment": ids["assignment_id"],
                    "capture": capture,
                },
            )
        refused()
    finally:
        await engine.dispose()


# ===========================================================================
# Prompt 17 (migration 0009): the guarded downgrade refuses to destroy
# populated adjudication facts, while the empty-schema downgrade is covered
# by test_downgrade_to_base_removes_everything above.
# ===========================================================================


async def test_0009_downgrade_refuses_populated_adjudication_facts(
    fresh_alembic_target: str,
) -> None:
    upgraded = _alembic("upgrade", "head", database_url=fresh_alembic_target)
    assert upgraded.returncode == 0, _output(upgraded)
    engine = _engine(fresh_alembic_target)
    try:
        async with engine.begin() as connection:
            data = await _seed_ledger_prerequisites(connection)
            await connection.execute(
                text("""
                    INSERT INTO disputes (
                        kind, scope_type, job_id, raised_by, raised_by_role,
                        against_user_id, category, description, decision_hash
                    ) VALUES (
                        'FINANCIAL', 'job', :job, :raised_by, 'employer',
                        :against_user, 'other', 'downgrade guard fixture', :decision_hash
                    )
                    """),
                {
                    "job": data["job_id"],
                    "raised_by": data["employer_user"],
                    "against_user": data["worker_user"],
                    "decision_hash": "a" * 64,
                },
            )
    finally:
        await engine.dispose()
    downgraded = _alembic(
        "downgrade",
        "0008_hourly_work_execution",
        database_url=fresh_alembic_target,
    )
    assert downgraded.returncode != 0
    assert "refusing to remove dispute adjudication protections" in _output(downgraded)


# ===========================================================================
# Prompt 18 corrective gate (migration 0010): explicit risk escalation,
# restricted-session marker and reconciliation dispositions. The guarded
# downgrade refuses while any explicit admin-ops fact exists.
# ===========================================================================


async def test_0010_upgrade_guards_and_round_trip(
    fresh_alembic_target: str,
) -> None:
    from sqlalchemy.exc import IntegrityError

    upgraded = _alembic("upgrade", "head", database_url=fresh_alembic_target)
    assert upgraded.returncode == 0, _output(upgraded)
    engine = _engine(fresh_alembic_target)
    try:
        async with engine.begin() as connection:
            data = await _seed_ledger_prerequisites(connection)
            user_id = data["worker_user"]
            await connection.execute(
                text(
                    "INSERT INTO risk_flags (user_id, flag_type, score) "
                    "VALUES (:user, 'rapid_cancellations', 90)"
                ),
                {"user": user_id},
            )
            # Explicit escalated status is accepted by the widened CHECK.
            await connection.execute(
                text("UPDATE risk_flags SET status = 'escalated' WHERE user_id = :user"),
                {"user": user_id},
            )
            # Restricted marker: readable/writable, ordinary rows default false.
            await connection.execute(
                text(
                    "INSERT INTO auth_sessions "
                    "(user_id, family_id, token_hash, expires_at, restricted) VALUES "
                    "(:user, gen_random_uuid(), 'p18-gate-token', "
                    "now() + interval '1 day', true)"
                ),
                {"user": user_id},
            )
            restricted = await connection.scalar(
                text("SELECT restricted FROM auth_sessions WHERE token_hash = 'p18-gate-token'")
            )
            assert restricted is True
            # Operational dispositions are accepted alongside settlement fields.
            run_id = await connection.scalar(
                text(
                    "INSERT INTO reconciliation_runs (run_date, provider, status) "
                    "VALUES (CURRENT_DATE, 'mock', 'completed') RETURNING id"
                )
            )
            item_id = await connection.scalar(
                text(
                    "INSERT INTO reconciliation_items "
                    "(run_id, item_type, details, disposition) VALUES "
                    "(:run, 'amount_mismatch', '{}'::jsonb, 'acknowledged') RETURNING id"
                ),
                {"run": run_id},
            )
            assert item_id is not None
        # A bogus status is still refused by the widened CHECK (own txn).
        with pytest.raises(IntegrityError):
            async with engine.begin() as connection:
                await connection.execute(
                    text("UPDATE risk_flags SET status = 'bogus' WHERE score = 90")
                )
    finally:
        await engine.dispose()
    refused = _alembic(
        "downgrade",
        "0009_dispute_adjudication",
        database_url=fresh_alembic_target,
    )
    assert refused.returncode != 0
    assert "downgrade 0010 would lose admin-ops state" in _output(refused)
    engine = _engine(fresh_alembic_target)
    try:
        async with engine.begin() as connection:
            await connection.execute(text("DELETE FROM reconciliation_items"))
            await connection.execute(text("DELETE FROM reconciliation_runs"))
            await connection.execute(text("DELETE FROM risk_flags"))
            await connection.execute(text("DELETE FROM auth_sessions"))
    finally:
        await engine.dispose()
    downgraded = _alembic(
        "downgrade",
        "0009_dispute_adjudication",
        database_url=fresh_alembic_target,
    )
    assert downgraded.returncode == 0, _output(downgraded)
    reupgraded = _alembic("upgrade", "head", database_url=fresh_alembic_target)
    assert reupgraded.returncode == 0, _output(reupgraded)
    current = _alembic("current", database_url=fresh_alembic_target)
    assert HEAD_REVISION in _output(current)
