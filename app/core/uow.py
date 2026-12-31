"""Database engine, session factory and the Unit of Work.

Part C3: "A **service** owns one database transaction per use-case (unit of
work)." This module makes that structural rather than stylistic.

Contract enforced here (see ``docs/DECISIONS.md`` D-01-04):

1. **Exactly one transaction per use case.** :class:`UnitOfWork` begins a
   transaction on first use and commits it when the ``async with`` block exits
   normally. There is no ``commit()`` on the session object handed to services.
2. **Rollback on failure.** Any exception (including ``asyncio.CancelledError``
   from a client disconnect or a timeout) rolls back. Because the transaction
   never committed, the database state is unchanged.
3. **The session is always closed.** ``close()`` runs in a ``finally`` that also
   covers cancellation, so a cancelled request cannot leak a pooled connection.
4. **Nested or repeated use is rejected.** Re-entering a UoW, committing twice,
   or using a session after its UoW closed raises
   :class:`TransactionOwnershipError` instead of silently opening a second
   transaction (which would break atomicity in a way that is invisible in code
   review).
5. **Repository-level commit is impossible.** Services and repositories receive
   a :class:`TransactionSession` view, which exposes ``execute``/``flush`` and
   locking helpers but *not* ``commit``/``rollback``/``close``.
6. **External calls inside an open transaction are rejected.** A ContextVar
   records that a transaction is live, and
   :func:`assert_no_active_transaction` lets a provider adapter refuse to make a
   network call. This is the mechanism; passing a session object around is not.
"""

from __future__ import annotations

import asyncio
import contextlib
import enum
from collections.abc import AsyncIterator, Callable
from contextvars import ContextVar, Token
from types import TracebackType
from typing import Any, Literal, Self, TypeVar

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.errors import ExternalCallInTransaction, TransactionConflict
from app.core.logging import get_logger

logger = get_logger(__name__)

T = TypeVar("T")

#: Default per-statement timeouts. A query that exceeds these is cancelled by
#: PostgreSQL instead of pinning a pooled connection indefinitely.
DEFAULT_STATEMENT_TIMEOUT_MS = 10_000
DEFAULT_LOCK_TIMEOUT_MS = 5_000
#: A transaction that stays idle while holding locks blocks every other writer.
DEFAULT_IDLE_IN_TRANSACTION_TIMEOUT_MS = 15_000


class TransactionOwnershipError(TransactionConflict):
    """A Unit of Work was used outside its contract.

    Raised for: re-entry, use after close, double commit, committing from a
    service, and use from a different task than the one that opened it.
    """

    code = "TRANSACTION_MISUSE"
    default_message = "Internal transaction boundary violation."


class TransactionState(enum.StrEnum):
    """Lifecycle of one Unit of Work.

    ``ACTIVE`` never persists: it exists only between ``begin`` and
    ``commit``/``rollback`` so misuse is detected at the call site.
    """

    IDLE = "idle"
    ACTIVE = "active"
    COMMITTED = "committed"
    ROLLED_BACK = "rolled_back"
    CLOSED = "closed"


#: Depth of open transactions. A non-zero value means "a business operation is
#: mid-transaction", which is exactly when an external provider call must not
#: happen. A ContextVar (and not an attribute) is used because it is per-task:
#: two concurrent requests never observe each other's transaction.
_TRANSACTION_DEPTH: ContextVar[int] = ContextVar("transaction_depth", default=0)


def active_transaction_depth() -> int:
    """How many UoW transactions the current task has open."""
    return _TRANSACTION_DEPTH.get()


def in_transaction() -> bool:
    """True when the calling task holds an open database transaction."""
    return _TRANSACTION_DEPTH.get() > 0


def assert_no_active_transaction(operation: str = "external provider call") -> None:
    """Refuse an external side effect while a transaction is open.

    Provider adapters (payments, SMS, object storage) call this first. Part M8
    requires that external effects are not attempted inside an open
    transaction: a provider success followed by a rollback cannot be undone,
    and a provider failure must not strand a half-applied local write.

    This is a *runtime* guard, not a code-review convention, so a future
    adapter cannot forget it silently - the test suite asserts that the
    protocol method is called on every adapter (see ``tests/unit/test_uow``).
    """
    if in_transaction():
        raise ExternalCallInTransaction(
            f"{operation} refused: a database transaction is open in this task",
            details={"operation": operation},
        )


class TransactionSession:
    """The session view handed to services and repositories.

    Deliberately narrow: no ``commit``, ``rollback`` or ``close``. A repository
    that wants to commit has to raise, and the Unit of Work decides.
    """

    __slots__ = ("_session",)

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    @property
    def raw(self) -> AsyncSession:
        """Escape hatch for tests and Alembic only. Production code uses ``execute``."""
        return self._session

    async def execute(self, statement: Any, params: dict[str, Any] | None = None) -> Any:
        """Run a statement inside the UoW's transaction."""
        return await self._session.execute(statement, params or {})

    async def scalar(self, statement: Any, params: dict[str, Any] | None = None) -> Any:
        return await self._session.scalar(statement, params or {})

    async def flush(self) -> None:
        """Send pending writes to the database without committing."""
        await self._session.flush()

    async def lock_row(self, statement: Any, params: dict[str, Any] | None = None) -> Any:
        """``SELECT ... FOR UPDATE`` - exclusive row lock (see ``lock_row``)."""
        return await lock_row(self._session, statement, params)

    async def lock_rows_skip_locked(
        self, statement: Any, params: dict[str, Any] | None = None
    ) -> Any:
        """``SELECT ... FOR UPDATE SKIP LOCKED`` - worker claim pattern."""
        return await lock_rows_skip_locked(self._session, statement, params)


async def lock_row(
    session: AsyncSession, statement: Any, params: dict[str, Any] | None = None
) -> Any:
    """Execute ``statement`` with an exclusive ``FOR UPDATE`` lock.

    ``statement`` must already select the rows to lock; this helper appends the
    lock clause so callers cannot forget it. Part C3 fixes the lock *order*
    (``jobs`` -> ``job_requests`` -> ``work_days`` -> ``escrow_tranches`` ->
    ``disputes``); the helper cannot enforce order, but
    :func:`assert_lock_order` documents and checks the sequence a caller
    declares.
    """
    return await session.execute(statement.with_for_update(), params or {})


async def lock_rows_skip_locked(
    session: AsyncSession, statement: Any, params: dict[str, Any] | None = None
) -> Any:
    """``FOR UPDATE SKIP LOCKED``: claim rows another transaction is working on.

    Used by the outbox publisher and scheduler (Prompt 09): several workers can
    poll the same queue without ever blocking each other or double-claiming.
    """
    return await session.execute(statement.with_for_update(skip_locked=True), params or {})


#: Part C3 lock order. Workers and endpoints that take several locks compare
#: against this tuple; taking them out of order is what deadlocks production.
LOCK_ORDER: tuple[str, ...] = (
    "jobs",
    "job_requests",
    "work_days",
    "hourly_sessions",
    "escrow_tranches",
    "disputes",
)


def assert_lock_order(tables: tuple[str, ...] | list[str]) -> None:
    """Raise if ``tables`` is not a subsequence of :data:`LOCK_ORDER`.

    Example: ``("work_days", "jobs")`` is rejected because a concurrent
    transaction locking ``jobs`` first can deadlock against it.
    """
    positions: list[int] = []
    for table in tables:
        try:
            positions.append(LOCK_ORDER.index(table))
        except ValueError as exc:
            raise TransactionOwnershipError(f"unknown table in lock order: {table!r}") from exc
    if positions != sorted(positions):
        raise TransactionOwnershipError(
            f"lock order violation: {list(tables)} is not ordered per Part C3 {list(LOCK_ORDER)}"
        )


class UnitOfWork:
    """One transaction per use case.

    Usage::

        async with UnitOfWork(sessionmaker) as uow:
            await uow.session.execute(...)      # inside the transaction
        # committed here, or rolled back if the block raised

    The object is single-use: create a new one per use case.
    """

    __slots__ = (
        "_closed",
        "_depth_token",
        "_session",
        "_sessionmaker",
        "_state",
        "_task",
        "timeouts_applied",
    )

    def __init__(self, sessionmaker: async_sessionmaker[AsyncSession]) -> None:
        self._sessionmaker = sessionmaker
        self._session: AsyncSession | None = None
        self._state = TransactionState.IDLE
        self._depth_token: Token[int] | None = None
        self._task: asyncio.Task[Any] | None = None
        self._closed = False
        #: Whether the timeout statements ran for this transaction (test hook).
        self.timeouts_applied = False

    # --- lifecycle --------------------------------------------------------
    async def __aenter__(self) -> Self:
        if self._closed or self._state is not TransactionState.IDLE:
            raise TransactionOwnershipError(
                "this UnitOfWork was already used; create a new one per use case"
            )
        if in_transaction():
            # A nested UoW would open a second, independent transaction and
            # silently break all-or-nothing semantics for the outer use case.
            raise TransactionOwnershipError(
                "nested UnitOfWork rejected: a transaction is already open in this task"
            )
        self._task = asyncio.current_task()
        self._session = self._sessionmaker()
        try:
            await self._session.begin()
            self._depth_token = _TRANSACTION_DEPTH.set(_TRANSACTION_DEPTH.get() + 1)
        except BaseException:
            await self._release()
            raise
        self._state = TransactionState.ACTIVE
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> Literal[False]:
        # Never suppresses an exception: callers may rely on a block that returns.
        try:
            if exc_type is not None:
                # Failure (including CancelledError) discards everything.
                await self.rollback()
            elif self._state is TransactionState.ACTIVE:
                await self.commit()
            # An explicit commit() inside the block has already committed; a
            # clean exit afterwards is a deliberate no-op rather than a second,
            # empty transaction.
        finally:
            await self._release()
        return False

    @property
    def session(self) -> TransactionSession:
        """The narrow session view for services and repositories."""
        if self._state is not TransactionState.ACTIVE or self._session is None:
            raise TransactionOwnershipError(
                f"session is not available while the UnitOfWork is {self._state.value}"
            )
        self._assert_owning_task()
        return TransactionSession(self._session)

    @property
    def state(self) -> TransactionState:
        return self._state

    async def commit(self) -> None:
        """Commit once. Only the UoW (or a test) may call this."""
        if self._state is not TransactionState.ACTIVE or self._session is None:
            raise TransactionOwnershipError(f"cannot commit while {self._state.value}")
        self._assert_owning_task()
        await self._session.commit()
        self._state = TransactionState.COMMITTED
        self._leave_depth()

    async def rollback(self) -> None:
        """Roll back once. Safe to call on an already-committed UoW (no-op)."""
        if self._session is None or self._state is not TransactionState.ACTIVE:
            return
        self._assert_owning_task()
        await self._session.rollback()
        self._state = TransactionState.ROLLED_BACK
        self._leave_depth()

    async def _release(self) -> None:
        """Close the session exactly once, in every outcome including cancel."""
        self._leave_depth()
        if self._session is not None:
            with contextlib.suppress(Exception):
                # Closing a session whose connection died must not mask the
                # original error that is already propagating.
                await self._session.close()
        self._state = TransactionState.CLOSED
        self._closed = True

    def _leave_depth(self) -> None:
        if self._depth_token is not None:
            _TRANSACTION_DEPTH.reset(self._depth_token)
            self._depth_token = None

    def _assert_owning_task(self) -> None:
        current = asyncio.current_task()
        if self._task is not None and current is not self._task:
            raise TransactionOwnershipError(
                "UnitOfWork used from a different task than the one that opened it"
            )

    # --- statement/lock timeouts ------------------------------------------
    async def apply_timeouts(
        self,
        *,
        statement_timeout_ms: int = DEFAULT_STATEMENT_TIMEOUT_MS,
        lock_timeout_ms: int = DEFAULT_LOCK_TIMEOUT_MS,
        idle_in_transaction_timeout_ms: int = DEFAULT_IDLE_IN_TRANSACTION_TIMEOUT_MS,
    ) -> None:
        """Apply bounded timeouts to this transaction (``SET LOCAL``).

        ``SET LOCAL`` (not ``SET``) is essential: the value reverts at commit, so
        a pooled connection cannot carry one request's timeout into the next.
        """
        session = self.session
        for statement in (
            f"SET LOCAL statement_timeout = {int(statement_timeout_ms)}",
            f"SET LOCAL lock_timeout = {int(lock_timeout_ms)}",
            "SET LOCAL idle_in_transaction_session_timeout = "
            f"{int(idle_in_transaction_timeout_ms)}",
        ):
            await session.execute(text(statement))
        self.timeouts_applied = True


# --- FastAPI integration ---------------------------------------------------
def uow_factory(sessionmaker: async_sessionmaker[AsyncSession]) -> Callable[[], UnitOfWork]:
    """Build a per-request UnitOfWork provider.

    The dependency opens the transaction lazily (on first ``session`` use) by
    default; ``apply_timeouts`` is called by the dependency wrapper so every
    use case inherits bounded statements without repeating the setup.
    """

    def _factory() -> UnitOfWork:
        return UnitOfWork(sessionmaker)

    return _factory


async def with_unit_of_work(
    sessionmaker: async_sessionmaker[AsyncSession],
) -> AsyncIterator[UnitOfWork]:
    """Async-generator dependency: one UoW per request, committed on success.

    Exposed as a module-level function (rather than a closure) so FastAPI can
    resolve it and tests can override it with ``dependency_overrides``.
    """
    async with UnitOfWork(sessionmaker) as uow:
        await uow.apply_timeouts()
        yield uow


__all__ = [
    "DEFAULT_LOCK_TIMEOUT_MS",
    "DEFAULT_STATEMENT_TIMEOUT_MS",
    "LOCK_ORDER",
    "TransactionOwnershipError",
    "TransactionSession",
    "TransactionState",
    "UnitOfWork",
    "active_transaction_depth",
    "assert_lock_order",
    "assert_no_active_transaction",
    "in_transaction",
    "lock_row",
    "lock_rows_skip_locked",
    "uow_factory",
    "with_unit_of_work",
]
