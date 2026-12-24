"""Shared test foundation (PROMPT 00 item 9).

Design rules taken from docs/SANDBOX.md and Part M8:

* Tests read ``DATABASE_URL`` and ``REDIS_URL`` from the environment. Nothing
  here starts, stops or requires Docker or testcontainers.
* Every destructive action goes through :mod:`app.core.testguards`, so a run
  pointed at the development or production database fails loudly instead of
  truncating it.
* Integration tests use *real* PostgreSQL and Redis and skip (never silently
  pass) when the services are absent.

Prompt 01 extends this file with the isolated-schema fixture, factories and the
FrozenClock fixture.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import os
import re
import time
from collections.abc import AsyncIterator, Callable, Iterator
from typing import Any

import pytest
from app.core.async_diagnostics import emit_async_diagnostic
from app.core.config import AppEnv, PaymentMode, Settings, StorageBackend, reset_settings_cache
from app.core.testguards import (
    UnsafeTestTargetError,
    assert_safe_test_database,
    assert_safe_test_redis,
    database_name_from_url,
    redis_db_index_from_url,
)

REQUIRED_ENV_VARS = ("DATABASE_URL", "REDIS_URL")


def pytest_configure(config: pytest.Config) -> None:
    """Register markers used by the suite (also declared in pyproject.toml)."""
    config.addinivalue_line("markers", "integration: needs real PostgreSQL and Redis")
    config.addinivalue_line("markers", "unit: pure logic, no external services")


def _diagnostic_test_identity(nodeid: str) -> dict[str, str]:
    """Return stable test file/function names, never parameter values."""
    parts = nodeid.split("::")
    filename = parts[0].rsplit("/", 1)[-1]
    function = parts[-1].split("[", 1)[0]

    def safe(value: str) -> str:
        return re.sub(r"[^A-Za-z0-9_.-]", "?", value)[:160]

    return {"file": safe(filename), "test": safe(function)}


def _write_ci_test_event(event: str, **details: Any) -> None:
    path_value = os.environ.get("MOKAMA_CI_DIAGNOSTICS_PATH")
    if not path_value:
        return
    payload = {
        "event": event,
        "phase": os.environ.get("MOKAMA_CI_DIAGNOSTICS_PHASE", "unknown"),
        "timestamp_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        **details,
    }
    try:
        path = os.fspath(path_value)
        os.makedirs(os.path.dirname(path) or ".", mode=0o700, exist_ok=True)
        fd = os.open(path, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
        try:
            os.write(
                fd,
                (json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n").encode(),
            )
        finally:
            os.close(fd)
    except OSError:
        return


@pytest.fixture
def ci_test_phase_marker(request: pytest.FixtureRequest) -> Callable[[str], None]:
    """Emit safe, opt-in test-operation markers to stdout and the CI event file."""
    identity = _diagnostic_test_identity(request.node.nodeid)

    def mark(stage: str) -> None:
        if os.environ.get("MOKAMA_PYTEST_TASK_DIAGNOSTICS") != "1":
            return
        safe_stage = re.sub(r"[^A-Za-z0-9_.-]", "?", stage)[:120]
        _write_ci_test_event("test_operation_marker", stage=safe_stage, **identity)
        print(
            f"CI_TEST_PHASE file={identity['file']} test={identity['test']} stage={safe_stage}",
            flush=True,
        )

    return mark


def pytest_collection_finish(session: pytest.Session) -> None:
    _write_ci_test_event("collection_finished", selected_count=len(session.items))


def pytest_runtest_logstart(nodeid: str, location: tuple[str, int | None, str]) -> None:
    _write_ci_test_event("test_started", **_diagnostic_test_identity(nodeid))


def pytest_runtest_logfinish(nodeid: str, location: tuple[str, int | None, str]) -> None:
    _write_ci_test_event("test_finished", **_diagnostic_test_identity(nodeid))


def _record_test_phase(phase: str, item: pytest.Item) -> Any:
    identity = _diagnostic_test_identity(item.nodeid)
    _write_ci_test_event("test_phase_started", test_phase=phase, **identity)
    outcome = yield
    exception = getattr(outcome, "excinfo", None)
    _write_ci_test_event(
        "test_phase_finished",
        test_phase=phase,
        status="raised" if exception else "finished",
        **({"exception_type": type(exception[1]).__name__} if exception else {}),
        **identity,
    )


@pytest.hookimpl(hookwrapper=True, tryfirst=True)
def pytest_runtest_setup(item: pytest.Item) -> Any:
    yield from _record_test_phase("setup", item)


@pytest.hookimpl(hookwrapper=True, tryfirst=True)
def pytest_runtest_call(item: pytest.Item) -> Any:
    yield from _record_test_phase("call", item)


@pytest.hookimpl(hookwrapper=True, tryfirst=True)
def pytest_runtest_teardown(item: pytest.Item) -> Any:
    yield from _record_test_phase("teardown", item)


@pytest.fixture(autouse=True)
async def _slow_async_task_diagnostics(request: pytest.FixtureRequest) -> AsyncIterator[None]:
    """Periodically dump safe stacks for pending tasks when CI opts in.

    Output excludes task reprs, local values, query text and application payloads.
    """
    if os.environ.get("MOKAMA_PYTEST_TASK_DIAGNOSTICS") != "1" or not inspect.iscoroutinefunction(
        request.node.obj
    ):
        yield
        return

    raw_interval = os.environ.get("MOKAMA_ASYNC_TASK_SNAPSHOT_SECONDS", "300")
    try:
        interval = min(300.0, max(1.0, float(raw_interval)))
    except ValueError:
        interval = 300.0

    def await_chain(awaitable: Any) -> list[dict[str, Any]]:
        chain: list[dict[str, Any]] = []
        seen: set[int] = set()
        current = awaitable
        while current is not None and id(current) not in seen and len(chain) < 24:
            seen.add(id(current))
            frame = getattr(current, "cr_frame", None)
            code = getattr(current, "cr_code", None)
            if code is None:
                frame = getattr(current, "gi_frame", frame)
                code = getattr(current, "gi_code", None)
            if code is None:
                frame = getattr(current, "ag_frame", frame)
                code = getattr(current, "ag_code", None)
            if code is not None:
                chain.append(
                    {
                        "file": os.path.basename(code.co_filename),
                        "function": code.co_name,
                        "line": frame.f_lineno if frame is not None else 0,
                    }
                )
            next_awaitable = getattr(current, "cr_await", None)
            if next_awaitable is None:
                next_awaitable = getattr(current, "gi_yieldfrom", None)
            if next_awaitable is None:
                next_awaitable = getattr(current, "ag_await", None)
            current = next_awaitable
        return chain

    async def report_pending_tasks() -> None:
        while True:
            await asyncio.sleep(interval)
            current = asyncio.current_task()
            pending = [
                task for task in asyncio.all_tasks() if task is not current and not task.done()
            ]
            snapshot = {
                "task_count": len(pending),
                "tasks": [
                    {
                        "name": task.get_name(),
                        "state": "cancel_requested" if task.cancelling() else "pending",
                        "await_chain": await_chain(task.get_coro()),
                    }
                    for task in pending
                ],
            }
            emit_async_diagnostic("pytest", "pending_async_tasks", task_snapshot=snapshot)
            _write_ci_test_event("async_task_snapshot", task_count=len(pending))

    watchdog = asyncio.create_task(report_pending_tasks(), name="async-task-diagnostic-watchdog")
    try:
        yield
    finally:
        watchdog.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await watchdog


@pytest.fixture(scope="session")
def test_database_url() -> str:
    """Return ``DATABASE_URL``, validated as an isolated test database."""
    url = os.environ.get("DATABASE_URL", "")
    if not url:
        pytest.skip('DATABASE_URL is not set; run: eval "$(bash scripts/sandbox_services.sh env)"')
    assert_safe_test_database(url)
    return url


@pytest.fixture(scope="session")
def test_redis_url() -> str:
    """Return ``REDIS_URL``, validated as the isolated test namespace (db 1)."""
    url = os.environ.get("REDIS_URL", "")
    if not url:
        pytest.skip('REDIS_URL is not set; run: eval "$(bash scripts/sandbox_services.sh env)"')
    try:
        assert_safe_test_redis(url)
    except UnsafeTestTargetError as exc:  # pragma: no cover - environment misuse
        pytest.fail(f"refusing to run tests against a non-test Redis namespace: {exc}")
    return url


@pytest.fixture(scope="session")
def dev_database_name() -> str:
    """The development database name, used by guard tests to prove it is refused."""
    return "mokama_dev"


@pytest.fixture
def test_settings(test_database_url: str, test_redis_url: str) -> Settings:
    """Settings object pinned to the sandbox test services."""
    return Settings(
        app_env=AppEnv.TEST,
        database_url=test_database_url,
        redis_url=test_redis_url,
        payment_mode=PaymentMode.MOCK,
        storage_backend=StorageBackend.LOCAL,
        allowed_origins=["http://localhost:3000"],
    )


@pytest.fixture(autouse=True)
def _clear_settings_cache() -> Iterator[None]:
    """Never let one test inherit another test's cached configuration."""
    reset_settings_cache()
    yield
    reset_settings_cache()


@pytest.fixture
def app_client_app(test_settings: Settings) -> object:
    """An ASGI app wired to the real sandbox services.

    Building the app does not open connections (the lifespan does), so this is a
    plain fixture; use it for tests that only inspect routes/state.
    """
    from app.main import create_app

    return create_app(test_settings)


def url_database_name(url: str) -> str:
    """Small helper re-exported for tests that assert on URL parsing."""
    return database_name_from_url(url)


def url_redis_index(url: str) -> int:
    return redis_db_index_from_url(url)


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Apply the ``unit``/``integration`` markers by directory.

    Two reasons this lives here rather than as module-level ``pytestmark``:

    * ``pytest -m unit`` must be a complete gate, so integration files have to be
      excluded explicitly (otherwise they simply were not selected, and a run
      where every integration test skipped still looked successful);
    * the ``integration_guard`` module must be selected by ``-m integration``
      even though a desktop-style skip would normally deselect nothing.

    A module that marks itself (``pytestmark = pytest.mark.integration``) keeps
    its own marker; the directory marker is added additively.
    """
    for item in items:
        path = str(item.fspath).replace("\\", "/")
        if "tests/unit/" in path:
            if not item.get_closest_marker("unit"):
                item.add_marker(pytest.mark.unit)
        elif "tests/integration/" in path and not item.get_closest_marker("integration"):
            item.add_marker(pytest.mark.integration)


# ===========================================================================
# Prompt 01 test foundation
# ===========================================================================
#
# PROMPT_01 item 12 asks for: schema created from migrations once, truncation
# between tests, an async client, a FrozenClock, factories and an error-envelope
# helper. The design constraints that matter here:
#
# * **Migrations, not ``metadata.create_all``.** Creating tables from the models
#   would let a model drift from its migration and still pass every test. Running
#   Alembic means the schema under test is the schema that ships.
# * **Truncate, not drop.** Re-running migrations per test is slow enough that
#   people stop running the suite. One migration at session scope, then
#   ``TRUNCATE`` per test, guarded by ``app.core.testguards``.
# * **Real PostgreSQL, never SQLite.** The idempotency reservation depends on
#   ``ON CONFLICT`` and row locking; SQLite would pass while production fails.


@pytest.fixture(scope="session")
def migrated_test_database(test_database_url: str) -> str:
    """Apply every migration once, then confirm the guard allowed it.

    Alembic is invoked as a subprocess with an explicit ``DATABASE_URL`` so the
    migration sees exactly the database the tests use (env.py resolves the URL
    through validated settings). A non-zero exit fails the whole session: a test
    suite running against a partly-migrated schema produces false passes.
    """
    import subprocess
    import sys

    assert_safe_test_database(test_database_url)
    env = {
        **os.environ,
        "DATABASE_URL": test_database_url,
        "MIGRATION_DATABASE_URL": test_database_url,
    }
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        capture_output=True,
        text=True,
        env=env,
        timeout=180,
        check=False,
    )
    if result.returncode != 0:
        pytest.fail(
            "alembic upgrade head failed against the test database\n"
            f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )
    return test_database_url


@pytest.fixture
def truncate_tables(migrated_test_database: str) -> Iterator[None]:
    """Empty every table after the test, using the guard-protected path.

    Runs *after* the test (``yield`` first) so a failing test still leaves a
    clean database for the next one. The guard is re-checked here rather than
    trusted from the session fixture: this is the destructive operation.
    """
    yield
    import asyncio

    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    assert_safe_test_database(migrated_test_database)

    async def _truncate() -> None:
        engine = create_async_engine(migrated_test_database)
        try:
            async with engine.begin() as connection:
                # Discovered, not hard-coded: a Prompt 02 table is truncated
                # automatically instead of silently leaking rows between tests.
                tables = (
                    (
                        await connection.execute(
                            text(
                                "SELECT tablename FROM pg_tables "
                                "WHERE schemaname = 'public' AND tablename <> 'alembic_version'"
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                if tables:
                    joined = ", ".join(f'public."{name}"' for name in tables)
                    await connection.execute(text(f"TRUNCATE {joined} RESTART IDENTITY CASCADE"))
        finally:
            await engine.dispose()

    asyncio.run(_truncate())


@pytest.fixture
async def db_engine(migrated_test_database: str) -> Any:
    """A dedicated engine for one test, disposed afterwards (no pool leak)."""
    from sqlalchemy.ext.asyncio import create_async_engine

    engine = create_async_engine(migrated_test_database, pool_size=5, max_overflow=0)
    try:
        yield engine
    finally:
        await engine.dispose()


@pytest.fixture
async def sessionmaker(db_engine: Any) -> Any:
    """Session factory matching the app's production configuration."""
    from app.core.db import create_sessionmaker

    return create_sessionmaker(db_engine)


@pytest.fixture
def frozen_clock() -> Any:
    """A clock pinned to a fixed instant; tests advance it explicitly.

    Prompt 01 item 4 and Part M8: business deadlines (24-hour confirmation
    windows, 72-hour escalation, the idempotency replay TTL) must be testable
    without sleeping, and nothing in ``app`` may read the wall clock directly.
    """
    from app.core.clock import FrozenClock

    return FrozenClock()


@pytest.fixture
async def integration_settings(test_database_url: str, test_redis_url: str) -> Settings:
    """Settings pinned to the sandbox services, with test-sized timeouts.

    The lease and wait values are shortened so crash-recovery tests finish in
    milliseconds instead of the production 30 s / 2 s.
    """
    return Settings(
        _env_file=None,
        app_env=AppEnv.TEST,
        database_url=test_database_url,
        redis_url=test_redis_url,
        payment_mode=PaymentMode.MOCK,
        storage_backend=StorageBackend.LOCAL,
        allowed_origins=["http://localhost:3000"],
        idempotency_lease_seconds=1,
        idempotency_wait_seconds=0.2,
        idempotency_poll_interval_seconds=0.01,
    )
