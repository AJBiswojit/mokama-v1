"""Idempotency: atomicity, fencing, crash recovery, and the durable-key contract.
Owner correction 4 requires concurrency tests with real PostgreSQL and independent
sessions, covering: simultaneous requests, stale ownership, lease reclamation,
rollback, payload conflicts, replay and crash recovery.
The mechanism under test is the ``INSERT ... ON CONFLICT DO NOTHING`` reservation
in :mod:`app.core.idempotency`. A simulated pre-check-then-act implementation
would pass a single-threaded test and fail here, which is the point.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest
from app.core.clock import FrozenClock
from app.core.config import Settings
from app.core.errors import IdempotencyConflict, IdempotencyInProgress
from app.core.idempotency import (
    EndpointResult,
    IdempotencyContext,
    IdempotencyStore,
    Reservation,
    ReservationOutcome,
    build_idempotency_context,
    describe_durable_key_contract,
    request_fingerprint,
    validate_key,
    wait_for_completion,
)
from sqlalchemy import text

pytestmark = pytest.mark.integration


@pytest.fixture
def clock() -> FrozenClock:
    return FrozenClock()


@pytest.fixture
def store(integration_settings: Settings, clock: FrozenClock) -> IdempotencyStore:
    return IdempotencyStore(integration_settings, clock)


@pytest.fixture
def scope() -> uuid.UUID:
    return uuid.uuid4()


def _owner(reservation: Reservation) -> uuid.UUID:
    """The fencing token of an *acquired* reservation.

    ``Reservation.owner_token`` is optional because a loser never receives one;
    an acquired reservation always has one, and asserting it here keeps the type
    honest without sprinkling ignores through the tests.
    """
    assert reservation.owner_token is not None
    return reservation.owner_token


async def _clean(engine: Any) -> None:
    async with engine.begin() as connection:
        await connection.execute(text("TRUNCATE idempotency_keys"))


@pytest.fixture(autouse=True)
async def _clean_keys(db_engine: Any) -> Any:
    await _clean(db_engine)
    yield db_engine
    await _clean(db_engine)


async def _reserve(
    store: IdempotencyStore,
    sessionmaker: Any,
    *,
    key: str,
    scope: uuid.UUID,
    fingerprint: str,
    route: str = "/api/v1/probe",
) -> Reservation:
    async with sessionmaker() as session:
        reservation = await store.reserve(
            session, key=key, scope=scope, route=route, request_hash=fingerprint
        )
        await session.commit()
    return reservation


def _fingerprint(scope: uuid.UUID, body: object = None) -> str:
    return request_fingerprint(scope=scope, method="POST", route="/api/v1/probe", body=body)


# --- key validation --------------------------------------------------------
@pytest.mark.parametrize(
    ("key", "reason"),
    [
        (None, "required"),
        ("", "at least"),
        ("short", "at least"),
        ("x" * 256, "at most"),
        ("has space inside", "unsupported characters"),
        ("has\nnewline", "unsupported characters"),
        ("注入-unicode", "unsupported characters"),
    ],
)
def test_invalid_keys_are_rejected(key: str | None, reason: str) -> None:
    from app.core.errors import BadRequest

    with pytest.raises(BadRequest) as excinfo:
        validate_key(key)
    assert reason in str(excinfo.value)


def test_valid_key_shapes_are_accepted() -> None:
    assert validate_key("  aaaa-bbbb-cccc-dddd  ") == "aaaa-bbbb-cccc-dddd"
    assert validate_key("550e8400-e29b-41d4-a716-446655440000")
    assert validate_key("order:1234/attempt=1")


# --- atomic reservation ----------------------------------------------------
async def test_first_request_acquires_and_twin_is_in_progress(
    store: IdempotencyStore, sessionmaker: Any, scope: uuid.UUID
) -> None:
    fingerprint = _fingerprint(scope)
    first = await _reserve(
        store, sessionmaker, key="key-00000001", scope=scope, fingerprint=fingerprint
    )
    assert first.outcome is ReservationOutcome.ACQUIRED
    assert first.owner_token is not None
    twin = await _reserve(
        store, sessionmaker, key="key-00000001", scope=scope, fingerprint=fingerprint
    )
    assert twin.outcome is ReservationOutcome.IN_PROGRESS
    assert twin.owner_token is None, "a loser must never receive a fencing token"


async def test_simultaneous_requests_execute_at_most_once(
    store: IdempotencyStore, sessionmaker: Any, scope: uuid.UUID
) -> None:
    """20 concurrent reservations on independent sessions: exactly one wins.
    This is the test a check-then-act implementation fails. Postgres serialises
    the conflicting inserts on the primary key, so the winner count is exact.
    """
    fingerprint = _fingerprint(scope)
    results = await asyncio.gather(
        *[
            _reserve(
                store, sessionmaker, key="key-concurrent", scope=scope, fingerprint=fingerprint
            )
            for _ in range(20)
        ]
    )
    outcomes = [r.outcome for r in results]
    assert outcomes.count(ReservationOutcome.ACQUIRED) == 1, outcomes
    assert outcomes.count(ReservationOutcome.IN_PROGRESS) == 19, outcomes
    owners = {r.owner_token for r in results if r.owner_token is not None}
    assert len(owners) == 1


async def test_same_key_different_body_conflicts(
    store: IdempotencyStore, sessionmaker: Any, scope: uuid.UUID
) -> None:
    await _reserve(
        store,
        sessionmaker,
        key="key-00000002",
        scope=scope,
        fingerprint=_fingerprint(scope, {"a": 1}),
    )
    conflict = await _reserve(
        store,
        sessionmaker,
        key="key-00000002",
        scope=scope,
        fingerprint=_fingerprint(scope, {"a": 2}),
    )
    assert conflict.outcome is ReservationOutcome.CONFLICT


async def test_key_is_scoped_per_actor(
    db_engine: Any, store: IdempotencyStore, sessionmaker: Any
) -> None:
    """The same key from two actors must not collide."""
    alice, bob = uuid.uuid4(), uuid.uuid4()
    a = await _reserve(
        store, sessionmaker, key="key-shared", scope=alice, fingerprint=_fingerprint(alice)
    )
    b = await _reserve(
        store, sessionmaker, key="key-shared", scope=bob, fingerprint=_fingerprint(bob)
    )
    assert a.outcome is ReservationOutcome.ACQUIRED
    assert b.outcome is ReservationOutcome.ACQUIRED
    async with db_engine.connect() as connection:
        count = (
            await connection.execute(text("SELECT count(*) FROM idempotency_keys"))
        ).scalar_one()
    assert count == 2


async def test_key_is_scoped_per_route(
    store: IdempotencyStore, sessionmaker: Any, scope: uuid.UUID
) -> None:
    """One key must not span two operations."""
    a = await _reserve(
        store, sessionmaker, key="key-route", scope=scope, fingerprint="f" * 64, route="/a"
    )
    b = await _reserve(
        store, sessionmaker, key="key-route", scope=scope, fingerprint="f" * 64, route="/b"
    )
    assert a.outcome is ReservationOutcome.ACQUIRED
    assert b.outcome is ReservationOutcome.ACQUIRED


# --- completion, replay, fencing ------------------------------------------
async def test_completed_response_is_replayed_verbatim(
    store: IdempotencyStore, sessionmaker: Any, scope: uuid.UUID
) -> None:
    fingerprint = _fingerprint(scope)
    reservation = await _reserve(
        store, sessionmaker, key="key-replay", scope=scope, fingerprint=fingerprint
    )
    async with sessionmaker() as session:
        assert reservation.owner_token is not None
        assert await store.complete(
            session,
            key="key-replay",
            scope=scope,
            route="/api/v1/probe",
            owner_token=_owner(reservation),
            status_code=201,
            body={"job_id": "abc", "amount_paise": 50000},
            headers={"Content-Type": "application/json", "Set-Cookie": "session=leak"},
        )
        await session.commit()
    replay = await _reserve(
        store, sessionmaker, key="key-replay", scope=scope, fingerprint=fingerprint
    )
    assert replay.outcome is ReservationOutcome.REPLAY
    assert replay.response_status == 201
    assert replay.response_body == {"job_id": "abc", "amount_paise": 50000}
    # Set-Cookie must not be replayed: it would hand a second client a live session.
    assert "Set-Cookie" not in (replay.response_headers or {})


async def test_stale_owner_cannot_complete_after_reclaim(
    integration_settings: Settings,
    clock: FrozenClock,
    store: IdempotencyStore,
    sessionmaker: Any,
    scope: uuid.UUID,
) -> None:
    """Fencing: the old owner's write must match zero rows."""
    fingerprint = _fingerprint(scope)
    original = await _reserve(
        store, sessionmaker, key="key-fence", scope=scope, fingerprint=fingerprint
    )
    # Let the lease expire, then reclaim from a second request.
    clock.advance(seconds=integration_settings.idempotency_lease_seconds + 1)
    reclaimer = await _reserve(
        store, sessionmaker, key="key-fence", scope=scope, fingerprint=fingerprint
    )
    assert reclaimer.outcome is ReservationOutcome.ACQUIRED
    assert reclaimer.attempt == 1
    assert reclaimer.owner_token != original.owner_token
    # The zombie owner wakes up and tries to commit its response.
    async with sessionmaker() as session:
        stored = await store.complete(
            session,
            key="key-fence",
            scope=scope,
            route="/api/v1/probe",
            owner_token=_owner(original),
            status_code=200,
            body={"zombie": True},
            headers={},
        )
        await session.commit()
    assert stored is False, "a stale owner must be fenced out"
    # And it cannot delete the live reservation either.
    async with sessionmaker() as session:
        released = await store.release(
            session,
            key="key-fence",
            scope=scope,
            route="/api/v1/probe",
            owner_token=_owner(original),
        )
        await session.commit()
    assert released is False, "a stale owner must not delete a reclaimed reservation"
    # The reclaimer can still complete.
    async with sessionmaker() as session:
        assert await store.complete(
            session,
            key="key-fence",
            scope=scope,
            route="/api/v1/probe",
            owner_token=_owner(reclaimer),
            status_code=200,
            body={"survivor": True},
            headers={},
        )
        await session.commit()


async def test_unexpired_lease_is_not_reclaimed(
    store: IdempotencyStore, sessionmaker: Any, scope: uuid.UUID
) -> None:
    """Reclaiming a *live* reservation would execute the operation twice."""
    await _reserve(
        store, sessionmaker, key="key-lease", scope=scope, fingerprint=_fingerprint(scope)
    )
    second = await _reserve(
        store, sessionmaker, key="key-lease", scope=scope, fingerprint=_fingerprint(scope)
    )
    assert second.outcome is ReservationOutcome.IN_PROGRESS


async def test_lease_reclamation_increments_attempt(
    integration_settings: Settings,
    clock: FrozenClock,
    store: IdempotencyStore,
    sessionmaker: Any,
    scope: uuid.UUID,
    db_engine: Any,
) -> None:
    await _reserve(
        store, sessionmaker, key="key-attempt", scope=scope, fingerprint=_fingerprint(scope)
    )
    for expected in (1, 2, 3):
        clock.advance(seconds=integration_settings.idempotency_lease_seconds + 1)
        reservation = await _reserve(
            store, sessionmaker, key="key-attempt", scope=scope, fingerprint=_fingerprint(scope)
        )
        assert reservation.outcome is ReservationOutcome.ACQUIRED
        assert reservation.attempt == expected
    async with db_engine.connect() as connection:
        row = (
            await connection.execute(
                text("SELECT attempt, state FROM idempotency_keys WHERE key = 'key-attempt'")
            )
        ).one()
    assert row.attempt == 3
    assert row.state == "in_progress"


# --- rollback / release ---------------------------------------------------
async def test_release_makes_the_key_reusable(
    store: IdempotencyStore, sessionmaker: Any, scope: uuid.UUID
) -> None:
    """A rolled-back use case must not poison the key for 24 hours."""
    reservation = await _reserve(
        store, sessionmaker, key="key-release", scope=scope, fingerprint=_fingerprint(scope)
    )
    async with sessionmaker() as session:
        released = await store.release(
            session,
            key="key-release",
            scope=scope,
            route="/api/v1/probe",
            owner_token=_owner(reservation),
        )
        await session.commit()
    assert released is True
    retry = await _reserve(
        store, sessionmaker, key="key-release", scope=scope, fingerprint=_fingerprint(scope)
    )
    assert retry.outcome is ReservationOutcome.ACQUIRED


async def test_release_is_conditional_on_ownership(
    store: IdempotencyStore, sessionmaker: Any, scope: uuid.UUID
) -> None:
    await _reserve(
        store, sessionmaker, key="key-cond", scope=scope, fingerprint=_fingerprint(scope)
    )
    async with sessionmaker() as session:
        released = await store.release(
            session,
            key="key-cond",
            scope=scope,
            route="/api/v1/probe",
            owner_token=uuid.uuid4(),  # not the owner
        )
        await session.commit()
    assert released is False
    still = await _reserve(
        store, sessionmaker, key="key-cond", scope=scope, fingerprint=_fingerprint(scope)
    )
    assert still.outcome is ReservationOutcome.IN_PROGRESS, "an outsider must not free the key"


# --- the full dependency lifecycle ---------------------------------------
async def _run_operation(
    *,
    context: IdempotencyContext,
    store: IdempotencyStore,
    sessionmaker: Any,
    clock: FrozenClock,
    settings: Settings,
    executed: list[str],
    fail: bool = False,
) -> EndpointResult:
    async def work(session: object) -> EndpointResult:
        executed.append(context.key)
        if fail:
            raise RuntimeError("business failure")
        return EndpointResult(status_code=201, body={"n": len(executed)})

    return await context.execute(
        store=store, sessionmaker=sessionmaker, work=work, clock=clock, settings=settings
    )


def _context(scope: uuid.UUID, key: str, body: object = None) -> IdempotencyContext:
    return IdempotencyContext(
        key=key, scope=scope, route="/api/v1/probe", request_hash=_fingerprint(scope, body)
    )


async def test_dependency_executes_once_and_replays(
    store: IdempotencyStore,
    sessionmaker: Any,
    clock: FrozenClock,
    integration_settings: Settings,
    scope: uuid.UUID,
) -> None:
    executed: list[str] = []
    first = await _run_operation(
        context=_context(scope, "dep-key-001"),
        store=store,
        sessionmaker=sessionmaker,
        clock=clock,
        settings=integration_settings,
        executed=executed,
    )
    second = await _run_operation(
        context=_context(scope, "dep-key-001"),
        store=store,
        sessionmaker=sessionmaker,
        clock=clock,
        settings=integration_settings,
        executed=executed,
    )
    assert executed == ["dep-key-001"], "the operation must run exactly once"
    assert first.status_code == second.status_code == 201
    assert first.body == second.body


async def test_dependency_reports_conflict_for_a_different_body(
    store: IdempotencyStore,
    sessionmaker: Any,
    clock: FrozenClock,
    integration_settings: Settings,
    scope: uuid.UUID,
) -> None:
    executed: list[str] = []
    await _run_operation(
        context=_context(scope, "dep-key-002", {"amount": 1}),
        store=store,
        sessionmaker=sessionmaker,
        clock=clock,
        settings=integration_settings,
        executed=executed,
    )
    with pytest.raises(IdempotencyConflict):
        await _run_operation(
            context=_context(scope, "dep-key-002", {"amount": 2}),
            store=store,
            sessionmaker=sessionmaker,
            clock=clock,
            settings=integration_settings,
            executed=executed,
        )
    assert executed == ["dep-key-002"]


async def test_dependency_concurrent_calls_execute_once(
    store: IdempotencyStore,
    sessionmaker: Any,
    clock: FrozenClock,
    integration_settings: Settings,
    scope: uuid.UUID,
) -> None:
    """Two simultaneous identical requests: one runs, the other replays or 409s."""
    executed: list[str] = []

    async def call() -> Any:
        try:
            return await _run_operation(
                context=_context(scope, "dep-key-003"),
                store=store,
                sessionmaker=sessionmaker,
                clock=clock,
                settings=integration_settings,
                executed=executed,
            )
        except IdempotencyInProgress as exc:
            return exc

    results = await asyncio.gather(call(), call())
    assert executed == ["dep-key-003"], f"executed {len(executed)} times, expected once"
    assert all(isinstance(r, (EndpointResult, IdempotencyInProgress)) for r in results)


@pytest.fixture
async def probe_business_table(db_engine: Any) -> Any:
    """A test-only table standing in for a business mutation.

    Prompt 01 creates no business tables, so the write a use case would perform is
    modelled here. Created and dropped around the test, like
    ``probe_operation_table``, so nothing leaks into the migrated schema.
    """
    async with db_engine.begin() as connection:
        await connection.execute(
            text(
                "CREATE TABLE IF NOT EXISTS probe_business_rows ("
                " id serial PRIMARY KEY, note text NOT NULL)"
            )
        )
        await connection.execute(text("TRUNCATE probe_business_rows"))
    try:
        yield db_engine
    finally:
        async with db_engine.begin() as connection:
            await connection.execute(text("DROP TABLE IF EXISTS probe_business_rows"))


async def test_a_returned_failure_does_not_commit_the_business_write(
    store: IdempotencyStore,
    sessionmaker: Any,
    clock: FrozenClock,
    integration_settings: Settings,
    scope: uuid.UUID,
    db_engine: Any,
    probe_business_table: Any,
) -> None:
    """A non-replayable result must not leave a committed mutation behind.

    The operation *returned* a 4xx rather than raising. The dependency releases the
    reservation so the client can retry, and the release used to happen inside the
    business transaction - which commits on exit. Any INSERT performed by the use
    case was therefore committed while the key became re-executable, so a retry
    applied the side effect twice. The transaction must be rolled back, and the
    release issued separately.
    """
    executed: list[str] = []

    async def work(session: Any) -> EndpointResult:
        executed.append("first")
        await session.execute(text("INSERT INTO probe_business_rows (note) VALUES ('side effect')"))
        return EndpointResult(status_code=422, body={"error": "invalid"})

    first = await _context(scope, "dep-key-fail-return").execute(
        store=store,
        sessionmaker=sessionmaker,
        work=work,
        clock=clock,
        settings=integration_settings,
    )
    assert first.status_code == 422

    async with db_engine.connect() as connection:
        committed = (
            await connection.execute(text("SELECT count(*) FROM probe_business_rows"))
        ).scalar_one()
    assert committed == 0, f"{committed} business row(s) committed with a failed response"

    # And the key is genuinely re-executable, which is the point of releasing it.
    async def retry_work(session: Any) -> EndpointResult:
        executed.append("retry")
        await session.execute(text("INSERT INTO probe_business_rows (note) VALUES ('retried')"))
        return EndpointResult(status_code=201, body={"ok": True})

    second = await _context(scope, "dep-key-fail-return").execute(
        store=store,
        sessionmaker=sessionmaker,
        work=retry_work,
        clock=clock,
        settings=integration_settings,
    )
    assert second.status_code == 201
    assert executed == ["first", "retry"]
    async with db_engine.connect() as connection:
        committed = (
            await connection.execute(text("SELECT count(*) FROM probe_business_rows"))
        ).scalar_one()
    assert committed == 1, "the successful retry must be committed exactly once"


async def test_a_returned_failure_is_not_replayed_as_a_success(
    store: IdempotencyStore,
    sessionmaker: Any,
    clock: FrozenClock,
    integration_settings: Settings,
    scope: uuid.UUID,
) -> None:
    """The failed result is not stored, so a retry executes instead of replaying."""
    executed: list[str] = []

    async def work(session: Any) -> EndpointResult:
        executed.append("fail")
        return EndpointResult(status_code=409, body={"error": "conflict"})

    first = await _context(scope, "dep-key-fail-replay").execute(
        store=store,
        sessionmaker=sessionmaker,
        work=work,
        clock=clock,
        settings=integration_settings,
    )
    assert first.status_code == 409

    async def ok_work(session: Any) -> EndpointResult:
        executed.append("ok")
        return EndpointResult(status_code=201, body={"ok": True})

    second = await _context(scope, "dep-key-fail-replay").execute(
        store=store,
        sessionmaker=sessionmaker,
        work=ok_work,
        clock=clock,
        settings=integration_settings,
    )
    assert second.status_code == 201, "the retry must execute, not replay the 409"
    assert executed == ["fail", "ok"]


async def test_dependency_releases_the_key_when_the_use_case_fails(
    store: IdempotencyStore,
    sessionmaker: Any,
    clock: FrozenClock,
    integration_settings: Settings,
    scope: uuid.UUID,
) -> None:
    """Crash *during* execution: nothing committed, key reusable."""
    executed: list[str] = []
    with pytest.raises(RuntimeError, match="business failure"):
        await _run_operation(
            context=_context(scope, "dep-key-004"),
            store=store,
            sessionmaker=sessionmaker,
            clock=clock,
            settings=integration_settings,
            executed=executed,
            fail=True,
        )
    # The reservation was released, so a legitimate retry can proceed.
    retry = await _run_operation(
        context=_context(scope, "dep-key-004"),
        store=store,
        sessionmaker=sessionmaker,
        clock=clock,
        settings=integration_settings,
        executed=executed,
    )
    assert retry.status_code == 201
    assert executed == ["dep-key-004", "dep-key-004"]


async def test_dependency_recovers_a_crashed_reservation_after_the_lease(
    store: IdempotencyStore,
    sessionmaker: Any,
    clock: FrozenClock,
    integration_settings: Settings,
    scope: uuid.UUID,
) -> None:
    """Crash *before* commit: the row is stranded in_progress until the lease ends."""
    # Simulate a process that reserved and died without releasing.
    await _reserve(
        store,
        sessionmaker,
        key="dep-key-005",
        scope=scope,
        fingerprint=_fingerprint(scope),
        route="/api/v1/probe",
    )
    # Before the lease expires the request must NOT execute.
    with pytest.raises(IdempotencyInProgress):
        await _run_operation(
            context=_context(scope, "dep-key-005"),
            store=store,
            sessionmaker=sessionmaker,
            clock=clock,
            settings=integration_settings,
            executed=[],
        )
    # After it expires, exactly one request reclaims and completes.
    clock.advance(seconds=integration_settings.idempotency_lease_seconds + 1)
    executed: list[str] = []
    result = await _run_operation(
        context=_context(scope, "dep-key-005"),
        store=store,
        sessionmaker=sessionmaker,
        clock=clock,
        settings=integration_settings,
        executed=executed,
    )
    assert executed == ["dep-key-005"]
    assert result.status_code == 201


async def test_oversized_response_is_not_stored_and_releases(
    integration_settings: Settings,
    store: IdempotencyStore,
    sessionmaker: Any,
    scope: uuid.UUID,
) -> None:
    """A body too large to replay must fail safe, not silently succeed."""
    reservation = await _reserve(
        store, sessionmaker, key="key-big", scope=scope, fingerprint=_fingerprint(scope)
    )
    huge = "x" * (integration_settings.idempotency_max_response_bytes + 100)
    async with sessionmaker() as session:
        stored = await store.complete(
            session,
            key="key-big",
            scope=scope,
            route="/api/v1/probe",
            owner_token=_owner(reservation),
            status_code=200,
            body={"payload": huge},
            headers={},
        )
        await session.commit()
    assert stored is False


# --- sweep ----------------------------------------------------------------
async def test_sweep_removes_only_expired_completed_rows(
    integration_settings: Settings,
    clock: FrozenClock,
    store: IdempotencyStore,
    sessionmaker: Any,
    scope: uuid.UUID,
    db_engine: Any,
) -> None:
    """Never sweep an in-progress row: its owner may still commit."""
    # One completed row that will expire, one fresh in-progress row.
    completed = await _reserve(
        store, sessionmaker, key="key-sweep-done", scope=scope, fingerprint=_fingerprint(scope, 1)
    )
    async with sessionmaker() as session:
        await store.complete(
            session,
            key="key-sweep-done",
            scope=scope,
            route="/api/v1/probe",
            owner_token=_owner(completed),
            status_code=200,
            body={"ok": True},
            headers={},
        )
        await session.commit()
    await _reserve(
        store, sessionmaker, key="key-sweep-live", scope=scope, fingerprint=_fingerprint(scope, 2)
    )
    clock.advance(seconds=integration_settings.idempotency_ttl_seconds + 1)
    async with sessionmaker() as session:
        removed = await store.sweep_expired(session)
        await session.commit()
    assert removed == 1
    async with db_engine.connect() as connection:
        rows = (
            await connection.execute(text("SELECT key, state FROM idempotency_keys ORDER BY key"))
        ).all()
    assert [(r.key, r.state) for r in rows] == [("key-sweep-live", "in_progress")]


# --- durable operation keys (the 01/02 boundary) -------------------------
@pytest.fixture
async def probe_operation_table(db_engine: Any) -> Any:
    """A throwaway stand-in for Prompt 02's payment-operation table.

    Created and dropped inside the test that needs it. An earlier version created
    it inline and never removed it, which leaked ``probe_operation_key`` into the
    database and made ``test_migrations.py`` (which asserts that Prompt 01 creates
    *only* ``idempotency_keys``) fail whenever it ran after this file.
    """
    async with db_engine.begin() as connection:
        await connection.execute(
            text(
                "CREATE TABLE IF NOT EXISTS probe_operation_key ("
                " operation_key text PRIMARY KEY,"
                " amount_paise bigint NOT NULL)"
            )
        )
        await connection.execute(text("TRUNCATE probe_operation_key"))
    try:
        yield db_engine
    finally:
        async with db_engine.begin() as connection:
            await connection.execute(text("DROP TABLE IF EXISTS probe_operation_key"))


async def test_expired_http_key_frees_replay_but_not_the_operation(
    integration_settings: Settings,
    clock: FrozenClock,
    store: IdempotencyStore,
    sessionmaker: Any,
    scope: uuid.UUID,
    db_engine: Any,
    probe_operation_table: Any,
) -> None:
    """Owner correction 2: HTTP expiry must never enable a duplicate *operation*.
    The scenario that must be impossible: an HTTP idempotency record expires, the
    client retries with the same key, and a second financial operation is
    created. This test demonstrates that the API record's lifetime is unrelated
    to the operation's uniqueness - the operation key is enforced by its own
    table, which Prompt 01 deliberately does not create.
    The ``probe_operation_key`` table below is an explicitly **test-only**
    fixture standing in for Prompt 02's payment table. See
    ``tests/integration/test_durable_key_contract.py`` for the registered
    production contract test that must run once Prompt 02 lands.
    """
    operation_key = "op-" + uuid.uuid4().hex
    executed: list[str] = []

    async def run() -> EndpointResult:
        async def work(session: Any) -> EndpointResult:
            # The *operation* table enforces at-most-once, independently of the
            # HTTP idempotency record.
            await session.execute(
                text(
                    "INSERT INTO probe_operation_key (operation_key, amount_paise) "
                    "VALUES (:k, 50000) ON CONFLICT (operation_key) DO NOTHING"
                ),
                {"k": operation_key},
            )
            executed.append(operation_key)
            return EndpointResult(status_code=201, body={"operation_key": operation_key})

        return await _context(scope, "key-durable", {"op": operation_key}).execute(
            store=store,
            sessionmaker=sessionmaker,
            work=work,
            clock=clock,
            settings=integration_settings,
        )

    await run()
    # The HTTP record is swept once its 24 h replay window elapses...
    clock.advance(seconds=integration_settings.idempotency_ttl_seconds + 1)
    async with sessionmaker() as session:
        await store.sweep_expired(session)
        await session.commit()
    # ...so the same key is accepted again (replay protection has lapsed)...
    await run()
    # ...but the *operation* still exists exactly once. A duplicate money
    # movement is therefore impossible even though the API forgot the request.
    async with db_engine.connect() as connection:
        count = (
            await connection.execute(
                text("SELECT count(*) FROM probe_operation_key WHERE operation_key = :k"),
                {"k": operation_key},
            )
        ).scalar_one()
    assert count == 1, "the durable operation key must survive HTTP idempotency expiry"
    assert describe_durable_key_contract()["guarantee"].startswith(
        "Expiring or deleting an HTTP idempotency record can never permit"
    )


def test_durable_key_contract_is_documented() -> None:
    contract = describe_durable_key_contract()
    assert set(contract) == {"http_idempotency_key", "durable_operation_key", "guarantee"}
    assert "Never expires" in contract["durable_operation_key"]


# --- request context ------------------------------------------------------
async def test_build_context_fingerprints_identity_and_body() -> None:
    from starlette.requests import Request

    def make_request(body_path: str, query: str = "", host: str = "203.0.113.9") -> Request:
        scope = {
            "type": "http",
            "method": "POST",
            "path": body_path,
            "headers": [(b"idempotency-key", b"key-context-01")],
            "query_string": query.encode(),
            "path_params": {"job_id": "11111111-1111-1111-1111-111111111111"},
            "client": (host, 1234),
            "server": ("testserver", 80),
            "scheme": "http",
        }
        scope["route"] = type("Route", (), {"path": "/api/v1/jobs/{job_id}/requests"})()
        return Request(scope)

    first = build_idempotency_context(
        make_request("/api/v1/jobs/a/requests"), key="key-context-01", body={"x": 1}
    )
    again = build_idempotency_context(
        make_request("/api/v1/jobs/a/requests"), key="key-context-01", body={"x": 1}
    )
    different_body = build_idempotency_context(
        make_request("/api/v1/jobs/a/requests"), key="key-context-01", body={"x": 2}
    )
    other_host = build_idempotency_context(
        make_request("/api/v1/jobs/a/requests", host="198.51.100.7"),
        key="key-context-01",
        body={"x": 1},
    )
    trace_only = build_idempotency_context(
        make_request("/api/v1/jobs/a/requests", query="request_id=abc"),
        key="key-context-01",
        body={"x": 1},
    )
    assert first.route == "/api/v1/jobs/{job_id}/requests", "route is the template"
    assert first.request_hash == again.request_hash
    assert first.request_hash != different_body.request_hash
    assert first.request_hash != other_host.request_hash, "a different actor is a different request"
    assert first.request_hash == trace_only.request_hash, (
        "a trace id must not change the fingerprint, or replay would never work"
    )


# --- audit findings: replay eligibility and reclamation of a vanished owner ---


async def test_error_response_is_not_replayed_and_the_key_stays_usable(
    store: IdempotencyStore,
    sessionmaker: Any,
    clock: FrozenClock,
    integration_settings: Settings,
    scope: uuid.UUID,
) -> None:
    """A failed operation must not pin the key to its failure.

    Audit finding: ``REPLAYABLE_STATUS`` was ``range(200, 500)``, so a committed
    4xx (a validation error, a 404, a 409) was stored as the replayable result.
    The client then fixes its payload and retries with the same key - the natural
    recovery for a validation error - and got the *old* error replayed forever,
    while a *different* fingerprint correctly produced a 409. The key became a
    dead end after any 4xx.

    Correct behaviour: 4xx/5xx are not replay-eligible. Nothing is recorded, the
    reservation is released, and the retry executes and succeeds.
    """
    executed: list[int] = []
    context = _context(scope, "key-audit-4xx", {"amount": 1})

    async def work_400(session: Any) -> EndpointResult:
        executed.append(400)
        return EndpointResult(status_code=400, body={"error": {"code": "VALIDATION_FAILED"}})

    first = await context.execute(
        store=store,
        sessionmaker=sessionmaker,
        work=work_400,
        clock=clock,
        settings=integration_settings,
    )
    assert first.status_code == 400

    # No replay record was written, and the reservation did not survive.
    async with sessionmaker() as session:
        rows = (
            await session.execute(
                text("SELECT state FROM idempotency_keys WHERE key = :k"),
                {"k": context.key},
            )
        ).all()
    assert rows == [], "a 4xx must not be stored as a replayable response"

    # The same key, same fingerprint, now succeeding: must execute, not replay.
    async def work_201(session: Any) -> EndpointResult:
        executed.append(201)
        return EndpointResult(status_code=201, body={"ok": True})

    second = await context.execute(
        store=store,
        sessionmaker=sessionmaker,
        work=work_201,
        clock=clock,
        settings=integration_settings,
    )
    assert second.status_code == 201
    assert executed == [400, 201], "the retry must execute rather than replay the error"

    # And a successful result *is* replayable afterwards.
    third = await context.execute(
        store=store,
        sessionmaker=sessionmaker,
        work=work_201,
        clock=clock,
        settings=integration_settings,
    )
    assert third.status_code == 201
    assert executed == [400, 201], "the successful result must replay, not re-execute"


async def test_replayable_status_excludes_error_classes() -> None:
    """Pin the boundary itself, so a future widening is a deliberate change."""
    from app.core.idempotency import REPLAYABLE_STATUS

    assert 200 in REPLAYABLE_STATUS
    assert 201 in REPLAYABLE_STATUS
    assert 302 in REPLAYABLE_STATUS
    for status in (400, 401, 404, 409, 422, 429, 500, 503):
        assert status not in REPLAYABLE_STATUS, f"{status} must not be replayable"


async def test_abandoned_reservation_is_reclaimed_and_executed(
    store: IdempotencyStore,
    sessionmaker: Any,
    clock: FrozenClock,
    integration_settings: Settings,
    scope: uuid.UUID,
) -> None:
    """A reservation whose owner vanished is taken over, not turned into a 409.

    Audit finding: ``wait_for_completion`` called ``reserve`` (which reclaims an
    expired lease with an ``UPDATE``) and then classified the result *without
    committing*. The reclaim was rolled back when the session closed, so the row
    stayed ``in_progress``; the loop re-read it, saw ``IN_PROGRESS`` again, spun to
    its deadline and answered ``IDEMPOTENCY_IN_PROGRESS`` although nobody was
    working. When the wait *did* acquire, it returned while still owning the
    reservation - one that nobody would ever commit.
    """
    context = _context(scope, "key-audit-abandoned", {"amount": 2})

    # First attempt dies without any cleanup: reserve commits, then the process is
    # gone before the business transaction starts.
    async with sessionmaker() as session:
        reservation = await store.reserve(
            session,
            key=context.key,
            scope=context.scope,
            route=context.route,
            request_hash=context.request_hash,
        )
        await session.commit()
    assert reservation.acquired

    # A twin arriving while the lease is still live must be told IN_PROGRESS and
    # must not steal the reservation.
    async with sessionmaker() as session:
        twin = await store.reserve(
            session,
            key=context.key,
            scope=context.scope,
            route=context.route,
            request_hash=context.request_hash,
        )
        await session.commit()
    assert twin.outcome is ReservationOutcome.IN_PROGRESS

    # The lease expires with nobody working.
    clock.advance(seconds=integration_settings.idempotency_lease_seconds + 1)

    executed: list[str] = []
    result = await _run_operation(
        context=context,
        store=store,
        sessionmaker=sessionmaker,
        clock=clock,
        settings=integration_settings,
        executed=executed,
    )
    assert result.status_code == 201
    assert executed == [context.key], "the abandoned reservation must be taken over"

    async with sessionmaker() as session:
        row = (
            await session.execute(
                text("SELECT state, attempt FROM idempotency_keys WHERE key = :k"),
                {"k": context.key},
            )
        ).first()
    assert row is not None and row.state == "completed"
    # The takeover is fenced by a new generation: the wait loop reclaimed (attempt
    # 1) and released it, so the caller inserted a fresh reservation which the store
    # records at attempt >= 1. Either way the dead owner completed nothing.
    assert row.attempt >= 1, "the takeover must be recorded as a new fencing generation"


async def test_a_dead_owner_cannot_delete_a_reclaimed_reservation(
    store: IdempotencyStore,
    sessionmaker: Any,
    clock: FrozenClock,
    integration_settings: Settings,
    scope: uuid.UUID,
) -> None:
    """The dead owner's late cleanup must not remove the *new* owner's row."""
    key = "key-audit-dead-release"
    async with sessionmaker() as session:
        first = await store.reserve(
            session, key=key, scope=scope, route="/api/v1/probe", request_hash="h" * 64
        )
        await session.commit()
    assert first.acquired
    dead_owner = _owner(first)

    clock.advance(seconds=integration_settings.idempotency_lease_seconds + 1)

    async with sessionmaker() as session:
        reclaimer = await store.reserve(
            session, key=key, scope=scope, route="/api/v1/probe", request_hash="h" * 64
        )
        await session.commit()
    assert reclaimer.acquired and reclaimer.attempt == 1

    # The old owner's release now matches zero rows: the owner token moved on.
    async with sessionmaker() as session:
        released = await store.release(
            session, key=key, scope=scope, route="/api/v1/probe", owner_token=dead_owner
        )
        await session.commit()
    assert released is False, "a stale owner deleted a reservation it no longer owned"

    async with sessionmaker() as session:
        row = (
            await session.execute(
                text("SELECT state, attempt FROM idempotency_keys WHERE key = :k"), {"k": key}
            )
        ).first()
    assert row is not None and row.state == "in_progress" and row.attempt == 1


async def test_wait_for_completion_commits_the_takeover_it_acquires(
    store: IdempotencyStore,
    sessionmaker: Any,
    clock: FrozenClock,
    integration_settings: Settings,
    scope: uuid.UUID,
) -> None:
    """The reclamation performed by the *wait loop* must survive its own session.

    This is the precise regression: ``wait_for_completion`` opens a session, calls
    ``reserve`` (which reclaims an expired lease with an ``UPDATE``) and used to
    close that session without committing. The reclaim vanished with it, so the
    row stayed ``in_progress`` and the loop span to its deadline. Driving the loop
    directly is the only way to observe that, because the caller's own acquire path
    would otherwise re-do the reclaim in a committed transaction and hide the bug.
    """
    context = _context(scope, "key-audit-wait", {"amount": 3})

    async with sessionmaker() as session:
        reservation = await store.reserve(
            session,
            key=context.key,
            scope=context.scope,
            route=context.route,
            request_hash=context.request_hash,
        )
        await session.commit()
    assert reservation.acquired

    clock.advance(seconds=integration_settings.idempotency_lease_seconds + 1)

    # First poll reclaims and then relinquishes, so the wait reports "try again".
    outcome = await wait_for_completion(
        store,
        sessionmaker,
        key=context.key,
        scope=context.scope,
        route=context.route,
        request_hash=context.request_hash,
        clock=clock,
        deadline_seconds=integration_settings.idempotency_wait_seconds,
        poll_seconds=integration_settings.idempotency_poll_interval_seconds,
    )
    assert outcome is None, "an acquired takeover must fall through to the caller"

    # The takeover was committed (attempt advanced) and then released, so the row
    # is gone rather than stuck at attempt 0.
    async with sessionmaker() as session:
        rows = (
            await session.execute(
                text("SELECT state, attempt FROM idempotency_keys WHERE key = :k"),
                {"k": context.key},
            )
        ).all()
    assert rows == [], "the waiter must release the reservation it acquired, not leak it"

    # And the caller can now run the operation normally.
    executed: list[str] = []
    result = await _run_operation(
        context=context,
        store=store,
        sessionmaker=sessionmaker,
        clock=clock,
        settings=integration_settings,
        executed=executed,
    )
    assert result.status_code == 201
    assert executed == [context.key]
