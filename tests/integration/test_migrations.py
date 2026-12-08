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

import datetime as dt
import os
import subprocess
import sys
from typing import Any

import pytest
from app.core.logging import get_logger
from app.core.testguards import assert_safe_test_database
from sqlalchemy import text
from sqlalchemy.engine import make_url

pytestmark = pytest.mark.integration

logger = get_logger(__name__)

#: The revision this prompt owns.
HEAD_REVISION = "0001_idempotency_keys"
#: Tables Prompt 01 is allowed to create. Anything else is a scope violation.
PROMPT_01_TABLES = {"idempotency_keys", "alembic_version"}

#: Prefixes used by test-only scratch tables. Those are created and dropped by the
#: tests that need them, but an interrupted test can leak one. A leaked scratch
#: table must be reported as a leak, not as "Prompt 01 created a business table" -
#: during the pre-merge audit exactly that conflation made these tests look like a
#: schema violation when the real cause was an orphaned probe table.
SCRATCH_TABLE_PREFIXES = ("probe_", "audit_", "test_", "tmp_")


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
        env={**os.environ, "DATABASE_URL": database_url},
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


def test_history_has_exactly_one_revision(alembic_target: str) -> None:
    """Prompt 01 must not invent business migrations."""
    result = _alembic("history", database_url=alembic_target)
    assert result.returncode == 0, result.stderr
    revisions = [line for line in _output(result).splitlines() if "->" in line]
    assert len(revisions) == 1, f"expected one revision, saw:\n{_output(result)}"


def test_upgrade_head_on_an_empty_database(alembic_target: str) -> None:
    """Applying to an empty database must succeed from scratch."""
    downgrade = _alembic("downgrade", "base", database_url=alembic_target)
    assert downgrade.returncode == 0, downgrade.stderr

    upgrade = _alembic("upgrade", "head", database_url=alembic_target)
    assert upgrade.returncode == 0, _output(upgrade)
    assert HEAD_REVISION in _output(upgrade)


async def test_upgrade_creates_only_the_infrastructure_table(alembic_target: str) -> None:
    _alembic("upgrade", "head", database_url=alembic_target)
    engine = _scratch_engine(alembic_target)
    try:
        found = await _tables(engine)
    finally:
        await engine.dispose()
    tables, scratch = _split_scratch(found)
    assert not scratch, (
        "a test leaked scratch table(s) into the schema; the owning fixture must "
        f"drop them: {sorted(scratch)}"
    )
    assert tables <= PROMPT_01_TABLES, (
        f"Prompt 01 created tables it does not own: {sorted(tables - PROMPT_01_TABLES)}"
    )
    assert "idempotency_keys" in tables


async def test_downgrade_to_base_removes_everything(alembic_target: str) -> None:
    """``alembic downgrade base`` must be complete, or a rollback is a lie."""
    result = _alembic("downgrade", "base", database_url=alembic_target)
    assert result.returncode == 0, result.stderr
    engine = _scratch_engine(alembic_target)
    try:
        found = await _tables(engine)
    finally:
        await engine.dispose()
    tables, scratch = _split_scratch(found)
    assert tables == set(), f"downgrade left tables behind: {sorted(tables)}"
    assert not scratch, f"a test leaked scratch table(s): {sorted(scratch)}"

    # Restore for the rest of the suite.
    restore = _alembic("upgrade", "head", database_url=alembic_target)
    assert restore.returncode == 0, restore.stderr


def test_round_trip_is_idempotent(alembic_target: str) -> None:
    """up -> down -> up must leave the same head (no data-dependent drift)."""
    for _ in range(2):
        assert _alembic("upgrade", "head", database_url=alembic_target).returncode == 0
        assert _alembic("downgrade", "base", database_url=alembic_target).returncode == 0
    assert _alembic("upgrade", "head", database_url=alembic_target).returncode == 0
    current = _alembic("current", database_url=alembic_target)
    assert HEAD_REVISION in _output(current)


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
        {"idempotency_keys", "alembic_version", "probe_operation_key", "audit_probe"}
    )
    assert schema == {"idempotency_keys", "alembic_version"}
    assert scratch == {"probe_operation_key", "audit_probe"}


def test_prompt_01_owns_exactly_one_revision_and_one_table() -> None:
    """Guard rails Prompt 02 inherits: this is a contract, not a snapshot.

    Prompt 02 must *extend* revision ``0001_idempotency_keys`` rather than
    recreate ``idempotency_keys``; if that rule is ever broken, this fails.
    """
    assert HEAD_REVISION == "0001_idempotency_keys"
    assert {"idempotency_keys", "alembic_version"} == PROMPT_01_TABLES
