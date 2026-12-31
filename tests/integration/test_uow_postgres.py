"""Unit of Work: transaction ownership, rollback, cancellation, cleanup.

Owner correction 3 is explicit: "Test successful transactions, exceptions,
cancellation, nested usage, transaction ownership and connection cleanup with
real PostgreSQL" and "Do not claim that passing a session object alone prevents
external calls."

Every test here therefore runs against real PostgreSQL (``mokama_test``), not a
mock: the properties under test - that a rollback really discards the write, that
a cancelled task really returns its connection to the pool, that
``FOR UPDATE SKIP LOCKED`` really lets two transactions proceed - are properties
of Postgres and asyncpg, and a fake would prove nothing.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from app.core.errors import ExternalCallInTransaction
from app.core.uow import (
    LOCK_ORDER,
    TransactionOwnershipError,
    TransactionState,
    UnitOfWork,
    active_transaction_depth,
    assert_lock_order,
    assert_no_active_transaction,
    in_transaction,
)
from sqlalchemy import Column, Integer, MetaData, Select, String, Table, select, text

pytestmark = pytest.mark.integration


#: Core table object for the scratch table. ``text()`` cannot be locked (no
#: ``with_for_update()``), so locking tests must use a real ``Table``.
_UOW_PROBE_METADATA = MetaData()
PROBE_TABLE = Table(
    "uow_probe",
    _UOW_PROBE_METADATA,
    Column("id", Integer, primary_key=True),
    Column("note", String(50)),
)


def _probe_select(probe_id: int | None = None) -> Select[tuple[int, str]]:
    statement = select(PROBE_TABLE.c.id, PROBE_TABLE.c.note).order_by(PROBE_TABLE.c.id)
    if probe_id is not None:
        statement = statement.where(PROBE_TABLE.c.id == probe_id)
    return statement


async def _create_scratch_table(engine: Any) -> None:
    """A test-only table: Prompt 01 owns no business tables.

    Using a scratch table (rather than a business table) keeps the 01/02 boundary
    honest - this suite proves the *transaction machinery*, not any domain model.
    """
    async with engine.begin() as connection:
        await connection.execute(
            text("CREATE TABLE IF NOT EXISTS uow_probe (id integer PRIMARY KEY, note text)")
        )


async def _count_rows(engine: Any) -> int:
    async with engine.connect() as connection:
        return int((await connection.execute(text("SELECT count(*) FROM uow_probe"))).scalar_one())


@pytest.fixture
async def probe_table(db_engine: Any) -> Any:
    await _create_scratch_table(db_engine)
    async with db_engine.begin() as connection:
        await connection.execute(text("TRUNCATE uow_probe"))
    yield db_engine
    async with db_engine.begin() as connection:
        await connection.execute(text("DROP TABLE IF EXISTS uow_probe"))


async def test_commit_persists_the_write(probe_table: Any, sessionmaker: Any) -> None:
    async with UnitOfWork(sessionmaker) as uow:
        await uow.session.execute(text("INSERT INTO uow_probe VALUES (1, 'committed')"))
        inside: TransactionState = uow.state
        assert inside is TransactionState.ACTIVE
        # Not visible to another connection until commit: proof the write is
        # inside a real transaction and not auto-committed.
        assert await _count_rows(probe_table) == 0
    assert uow.state is TransactionState.CLOSED
    assert await _count_rows(probe_table) == 1


async def test_exception_rolls_back_the_write(probe_table: Any, sessionmaker: Any) -> None:
    with pytest.raises(RuntimeError, match="business failure"):
        async with UnitOfWork(sessionmaker) as uow:
            await uow.session.execute(text("INSERT INTO uow_probe VALUES (2, 'rolled back')"))
            raise RuntimeError("business failure")
    assert uow.state is TransactionState.CLOSED
    assert await _count_rows(probe_table) == 0, "a failed use case must leave no trace"


async def test_cancellation_rolls_back_and_closes(probe_table: Any, sessionmaker: Any) -> None:
    """A client disconnect cancels the task; the transaction must not commit."""
    started = asyncio.Event()

    async def use_case() -> None:
        async with UnitOfWork(sessionmaker) as uow:
            await uow.session.execute(text("INSERT INTO uow_probe VALUES (3, 'cancelled')"))
            started.set()
            await asyncio.sleep(30)  # cancelled here

    task = asyncio.create_task(use_case())
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert await _count_rows(probe_table) == 0, "cancellation must roll back, not commit"
    # Depth is task-local: the cancelled task cannot leak its context into ours.
    assert active_transaction_depth() == 0


async def test_cancellation_returns_the_connection_to_the_pool(
    probe_table: Any, sessionmaker: Any
) -> None:
    """No leaked connection after cancellation - checked against the pool itself."""
    engine = probe_table
    baseline = engine.pool.checkedout()
    started = asyncio.Event()

    async def use_case() -> None:
        async with UnitOfWork(sessionmaker) as uow:
            await uow.session.execute(text("SELECT 1"))
            started.set()
            await asyncio.sleep(30)

    task = asyncio.create_task(use_case())
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.05)  # let the pool's release callback run
    assert engine.pool.checkedout() == baseline


async def test_nested_unit_of_work_is_rejected(sessionmaker: Any) -> None:
    """A nested UoW would open a second transaction and silently break atomicity."""
    async with UnitOfWork(sessionmaker) as outer:
        with pytest.raises(TransactionOwnershipError, match="nested"):
            async with UnitOfWork(sessionmaker):
                pass  # pragma: no cover - must not be reached
        assert outer.state is TransactionState.ACTIVE


async def test_reusing_a_finished_unit_of_work_is_rejected(sessionmaker: Any) -> None:
    uow = UnitOfWork(sessionmaker)
    async with uow:
        pass
    with pytest.raises(TransactionOwnershipError, match="already used"):
        async with uow:
            pass  # pragma: no cover


async def test_double_commit_is_rejected(sessionmaker: Any) -> None:
    """Committing twice would be a second, empty transaction - never intended."""
    async with UnitOfWork(sessionmaker) as uow:
        await uow.commit()
        with pytest.raises(TransactionOwnershipError, match="cannot commit"):
            await uow.commit()


async def test_session_access_after_close_is_rejected(sessionmaker: Any) -> None:
    async with UnitOfWork(sessionmaker) as uow:
        assert uow.session is not None
    with pytest.raises(TransactionOwnershipError):
        _ = uow.session


async def test_narrow_session_hides_commit_and_rollback(sessionmaker: Any) -> None:
    """Repository-level commit must be impossible, not merely discouraged."""
    async with UnitOfWork(sessionmaker) as uow:
        session = uow.session
        assert not hasattr(session, "commit"), "the service-facing session must not expose commit"
        assert not hasattr(session, "rollback")
        assert not hasattr(session, "close")


async def test_external_call_inside_transaction_is_refused(sessionmaker: Any) -> None:
    """The runtime guard a provider adapter calls (correction 3)."""
    # Outside a transaction: allowed.
    assert_no_active_transaction("sms send")

    async with UnitOfWork(sessionmaker):
        assert in_transaction() is True
        with pytest.raises(ExternalCallInTransaction) as excinfo:
            assert_no_active_transaction("payment capture")
        assert excinfo.value.code == "EXTERNAL_CALL_IN_TRANSACTION"
        assert "payment capture" in str(excinfo.value)

    # Released again by the UoW, so a later provider call is fine.
    assert in_transaction() is False
    assert_no_active_transaction("payment capture")


async def test_concurrent_transactions_in_sibling_tasks_are_independent(
    probe_table: Any, sessionmaker: Any
) -> None:
    """Two concurrent use cases must not see or disturb each other's transaction.

    Note on ContextVar semantics: ``asyncio.create_task`` *copies* the creating
    task's context, so a task spawned from inside a transaction inherits
    ``depth=1``. That direction is safe - it makes an inherited provider call
    fail closed - and a set in the child never propagates back to the parent.
    What must be true is the converse: each request task starts from the server's
    context (depth 0), and two live transactions do not interfere.
    """
    assert active_transaction_depth() == 0, "the test task itself holds no transaction"

    async def use_case() -> tuple[int, bool]:
        async with UnitOfWork(sessionmaker):
            await asyncio.sleep(0)  # interleave with the other task
            depth = active_transaction_depth()
            open_now = in_transaction()
        return depth, open_now

    # Siblings created from a clean context: each sees exactly its own depth.
    results = await asyncio.gather(use_case(), use_case())
    assert [depth for depth, _ in results] == [1, 1]
    assert all(is_open is True for _, is_open in results)

    # Both committed, and the parent context was never mutated by the children.
    assert active_transaction_depth() == 0
    assert await _count_rows(probe_table) == 0  # the probe wrote nothing


async def test_child_task_inherits_the_transaction_guard_conservatively(
    sessionmaker: Any,
) -> None:
    """A task spawned inside a transaction inherits the guard (fails closed)."""
    inherited: list[bool] = []

    async def background() -> None:
        inherited.append(in_transaction())

    async with UnitOfWork(sessionmaker):
        await asyncio.create_task(background())
    assert inherited == [True], (
        "a task created inside a transaction must inherit the guard so it cannot "
        "silently make a provider call while the parent's transaction is open"
    )

    # And once the parent released, a new task sees a clean context.
    await asyncio.create_task(background())
    assert inherited == [True, False]


async def test_statement_and_lock_timeouts_are_applied_and_local(
    probe_table: Any, sessionmaker: Any
) -> None:
    """``SET LOCAL`` must not leak into the next request on the same connection."""
    async with UnitOfWork(sessionmaker) as uow:
        await uow.apply_timeouts(statement_timeout_ms=1234, lock_timeout_ms=567)
        assert uow.timeouts_applied is True
        statement_timeout = (await uow.session.execute(text("SHOW statement_timeout"))).scalar_one()
        lock_timeout = (await uow.session.execute(text("SHOW lock_timeout"))).scalar_one()
        assert statement_timeout == "1234ms"
        assert lock_timeout == "567ms"

    # A brand new transaction on a (possibly reused) pooled connection is clean.
    async with UnitOfWork(sessionmaker) as fresh:
        value = (await fresh.session.execute(text("SHOW statement_timeout"))).scalar_one()
        # ``SHOW`` returns the server default ("0" means no timeout), never the
        # value set inside the previous transaction.
        assert value in {"0", "0ms"}, f"SET LOCAL leaked outside its transaction: {value!r}"


async def test_statement_timeout_actually_cancels_a_slow_query(sessionmaker: Any) -> None:
    """The timeout must be enforced by Postgres, not merely set."""
    async with UnitOfWork(sessionmaker) as uow:
        await uow.apply_timeouts(statement_timeout_ms=100)
        with pytest.raises(Exception, match=r"statement timeout|canceling statement"):
            await uow.session.execute(text("SELECT pg_sleep(2)"))


async def test_for_update_blocks_a_conflicting_writer(
    probe_table: Any, db_engine: Any, sessionmaker: Any
) -> None:
    """``lock_row`` must take a real exclusive lock.

    Uses the SQLAlchemy Core table object, not ``text()``: ``text()`` returns a
    ``TextClause``, which has no ``with_for_update()``, so the helper would raise
    instead of locking. The helper's contract is "a selectable", and the test has
    to exercise what callers will actually pass.
    """
    async with db_engine.begin() as connection:
        await connection.execute(text("INSERT INTO uow_probe VALUES (10, 'locked')"))

    selectable = _probe_select(10)
    holder_ready = asyncio.Event()
    release_holder = asyncio.Event()

    async def holder() -> None:
        async with UnitOfWork(sessionmaker) as uow:
            rows = (await uow.session.lock_row(selectable)).all()
            assert [row.id for row in rows] == [10]
            holder_ready.set()
            await release_holder.wait()

    async def contender() -> None:
        async with UnitOfWork(sessionmaker) as uow:
            await uow.apply_timeouts(lock_timeout_ms=100)
            with pytest.raises(Exception, match=r"lock timeout|canceling statement"):
                await uow.session.lock_row(selectable)

    holder_task = asyncio.create_task(holder())
    await asyncio.wait_for(holder_ready.wait(), timeout=10)
    try:
        # The contender must be *blocked* by the lock, then released by the
        # timeout - never allowed through.
        await asyncio.wait_for(contender(), timeout=10)
    finally:
        release_holder.set()
        await asyncio.wait_for(holder_task, timeout=10)


async def test_skip_locked_lets_concurrent_workers_proceed(
    probe_table: Any, db_engine: Any, sessionmaker: Any
) -> None:
    """``FOR UPDATE SKIP LOCKED`` is what makes the outbox multi-worker safe."""
    async with db_engine.begin() as connection:
        await connection.execute(
            text("INSERT INTO uow_probe VALUES (20, 'a'), (21, 'b'), (22, 'c')")
        )

    selectable = _probe_select()
    claimed: list[list[int]] = []
    first_ready = asyncio.Event()
    release_first = asyncio.Event()

    async def worker(hold: bool) -> None:
        async with UnitOfWork(sessionmaker) as uow:
            rows = (await uow.session.lock_rows_skip_locked(selectable)).all()
            claimed.append([row.id for row in rows])
            if hold:
                first_ready.set()
                await release_first.wait()

    first = asyncio.create_task(worker(True))
    await asyncio.wait_for(first_ready.wait(), timeout=10)
    second = asyncio.create_task(worker(False))
    # Must not block: SKIP LOCKED steps over the rows the first worker holds.
    await asyncio.wait_for(second, timeout=10)
    release_first.set()
    await asyncio.wait_for(first, timeout=10)

    assert claimed[0] == [20, 21, 22]
    assert claimed[1] == [], "the second worker must skip locked rows, not duplicate claims"


async def test_rollback_on_dependency_failure_keeps_database_clean(
    probe_table: Any, sessionmaker: Any
) -> None:
    """A failure after several statements still rolls back everything."""
    with pytest.raises(ValueError):
        async with UnitOfWork(sessionmaker) as uow:
            await uow.session.execute(text("INSERT INTO uow_probe VALUES (30, 'x')"))
            await uow.session.execute(text("INSERT INTO uow_probe VALUES (31, 'y')"))
            await uow.session.flush()
            raise ValueError("validation failed late")
    assert await _count_rows(probe_table) == 0


def test_lock_order_matches_part_c3() -> None:
    """The declared lock order is the one in the specification."""
    assert LOCK_ORDER == (
        "jobs",
        "job_requests",
        "work_days",
        "hourly_sessions",
        "escrow_tranches",
        "disputes",
    )


def test_lock_order_violation_is_rejected() -> None:
    assert_lock_order(["jobs", "work_days"])  # correct order: accepted
    with pytest.raises(TransactionOwnershipError, match="lock order violation"):
        assert_lock_order(["work_days", "jobs"])
    with pytest.raises(TransactionOwnershipError, match="unknown table"):
        assert_lock_order(["not_a_table"])


async def test_commit_happens_exactly_once(probe_table: Any, sessionmaker: Any) -> None:
    """Count the actual COMMITs on the wire, not just the end state.

    A session that commits twice (for example ``__aexit__`` committing again after
    an explicit ``commit()``) leaves the same rows behind, so a state-only test
    cannot see it - but the second commit starts and ends a second transaction,
    which breaks "exactly one transaction per use case".
    """
    commits: list[str] = []

    from sqlalchemy import event

    def record(conn: Any) -> None:
        commits.append("commit")

    event.listen(probe_table.sync_engine, "commit", record)
    try:
        async with UnitOfWork(sessionmaker) as uow:
            await uow.session.execute(text("INSERT INTO uow_probe VALUES (11, 'once')"))
    finally:
        event.remove(probe_table.sync_engine, "commit", record)

    assert len(commits) == 1, f"expected exactly one COMMIT, saw {len(commits)}"
    assert await _count_rows(probe_table) == 1


async def test_explicit_commit_inside_the_block_is_not_repeated_on_exit(
    probe_table: Any, sessionmaker: Any
) -> None:
    """``__aexit__`` must not open a second transaction after an explicit commit."""
    commits: list[str] = []

    from sqlalchemy import event

    def record(conn: Any) -> None:
        commits.append("commit")

    event.listen(probe_table.sync_engine, "commit", record)
    try:
        async with UnitOfWork(sessionmaker) as uow:
            await uow.session.execute(text("INSERT INTO uow_probe VALUES (12, 'explicit')"))
            await uow.commit()
    finally:
        event.remove(probe_table.sync_engine, "commit", record)

    assert len(commits) == 1, f"explicit commit was repeated: {len(commits)} COMMITs"
    assert await _count_rows(probe_table) == 1


async def test_transaction_guard_is_reset_when_the_use_case_raises(
    probe_table: Any, sessionmaker: Any
) -> None:
    """A failed use case must not leave the ContextVar claiming a transaction."""
    with pytest.raises(RuntimeError):
        async with UnitOfWork(sessionmaker):
            assert in_transaction() is True
            raise RuntimeError("boom")

    assert in_transaction() is False, "the guard leaked into the caller's context"
    assert active_transaction_depth() == 0

    # And the next use case in the same task works normally.
    async with UnitOfWork(sessionmaker) as uow:
        await uow.session.execute(text("INSERT INTO uow_probe VALUES (13, 'after')"))
    assert await _count_rows(probe_table) == 1
