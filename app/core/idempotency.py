"""Persistent, atomic HTTP idempotency.

Part M8 (binding): "API idempotency reservation + state change + stored response
**commit atomically**; hash includes actor, method, route, canonical body, path and
relevant query. Same key/different hash returns 409; in-progress returns explicit
retry response. Retain durable financial operation keys beyond API replay TTL."

Why a pre-check is not enough
-----------------------------
The obvious implementation - ``SELECT`` the key, and if absent do the work and
``INSERT`` - has a race that silently executes the business operation twice:
two requests both see "absent", both run, and one ``INSERT`` fails with a
duplicate key *after* the money has moved.

So the reservation is an ``INSERT ... ON CONFLICT DO NOTHING``. Postgres
serialises the conflicting inserters on the unique index, and exactly one wins.
The winner learns it won because a row came back; every loser gets zero rows and
knows it lost. That single statement is the concurrency arbitration point.

Lifecycle
---------
``reserve`` (own transaction) -> business work inside the caller's UoW ->
``complete`` (caller's transaction) -> ``release`` on failure.
::

    winner:  BEGIN; INSERT .. ON CONFLICT DO NOTHING RETURNING; COMMIT;
             BEGIN;  <business work + lock the reservation FOR UPDATE>
                     UPDATE .. SET state='completed', response=...;  COMMIT;
    loser:   BEGIN; INSERT .. RETURNING (0 rows); COMMIT;
             -> row is completed  : replay the stored response
             -> row is in progress: bounded wait, then 409 + Retry-After
             -> hash differs      : 409 IDEMPOTENCY_KEY_REUSED (never retried)

Crash matrix (each case has an integration test)
------------------------------------------------
* crash **before** reserve: no row, client retries freely.
* crash **after** reserve, **before** commit: the row is ``in_progress`` with a
  lease; once the lease expires another request reclaims it (owner token rotates,
  ``attempt`` increments). The dead owner cannot commit afterwards: every write
  it makes is conditioned on its old owner token and matches zero rows.
* crash **during** execution: same as above - nothing was committed, so there is
  nothing to undo beyond the reservation.
* crash **after** commit, **before** the response reached the client: the caller
  retries, finds ``completed``, and receives the identical stored response.
* crash **after** reservation but the *business* transaction rolled back: the
  reservation is released conditionally on ownership, so the key is reusable and
  no phantom "completed" record exists.

What is persisted, and what is not
----------------------------------
Only JSON response bodies for **2xx and 4xx** are replayable. A 5xx is a
transient server failure: replaying it would let one blip poison a key for 24 h,
so a failed 5xx releases the reservation instead. Request bodies are *never*
stored - only a SHA-256 fingerprint - so a password, OTP or access token sent in
the body cannot be recovered from this table. ``Set-Cookie`` and
``WWW-Authenticate`` are stripped from replayable headers for the same reason.

Durable operation keys
----------------------
The 24-hour TTL here is a *replay* window. A financial operation identifier is a
different thing entirely: it is business state that must outlive any HTTP
retry, and it lives in the owning module's table with its own UNIQUE constraint
(Prompt 02+). Nothing in this module can expire, delete or reuse such an
identifier - see :func:`describe_durable_key_contract` and the tests that prove
an expired HTTP key cannot re-drive an operation.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import enum
import json
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Protocol

from sqlalchemy import and_, delete, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.core.clock import Clock
from app.core.config import Settings
from app.core.errors import (
    BadRequest,
    IdempotencyConflict,
    IdempotencyInProgress,
)
from app.core.logging import get_logger
from app.core.security import sha256_hex
from app.db.models.idempotency import (
    MAX_KEY_LENGTH,
    STATE_COMPLETED,
    STATE_IN_PROGRESS,
    IdempotencyKey,
)

logger = get_logger(__name__)

#: Header name from Part C4.
IDEMPOTENCY_HEADER = "Idempotency-Key"

#: Shortest key accepted. RFC 4122 UUIDs are 36 characters; allowing shorter
#: keys invites ``"1"``, which collides across unrelated operations.
MIN_KEY_LENGTH = 8

#: Characters permitted in a key. Printable ASCII minus whitespace and the
#: separators we use internally, so a key cannot smuggle in a header injection
#: or a control character that breaks log output.
_ALLOWED_KEY = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_.:+/=")

#: Status codes whose response may be **stored and replayed**.
#:
#: 2xx and 3xx only. A 4xx/5xx is deliberately *not* replay-eligible: those carry
#: no committed mutation, and storing one would pin the failure to the key
#: forever. The client fixes the request and retries with the same key - the
#: natural behaviour after a validation error - and must be allowed to succeed.
#: Storing a 400 made that retry replay the *old* 400 while the new body had a
#: different fingerprint, so the client could never recover with that key.
REPLAYABLE_STATUS = range(200, 400)

#: Response headers that are safe and useful to replay.
REPLAYABLE_HEADERS: frozenset[str] = frozenset(
    {"content-type", "x-request-id", "etag", "location", "retry-after"}
)


class ReservationOutcome(enum.StrEnum):
    """Result of :meth:`IdempotencyStore.reserve`."""

    ACQUIRED = "acquired"
    REPLAY = "replay"
    IN_PROGRESS = "in_progress"
    CONFLICT = "conflict"


@dataclass(frozen=True, slots=True)
class Reservation:
    """The decision returned by ``reserve``.

    ``owner_token`` is the fencing token: it must be presented to ``complete`` or
    ``release`` and will not match if another request reclaimed the reservation.
    """

    outcome: ReservationOutcome
    owner_token: uuid.UUID | None = None
    attempt: int = 0

    #: Populated for REPLAY.
    response_status: int | None = None
    response_body: Any = None
    response_headers: dict[str, str] | None = None

    @property
    def acquired(self) -> bool:
        return self.outcome is ReservationOutcome.ACQUIRED


def validate_key(raw: str | None) -> str:
    """Validate the client's ``Idempotency-Key``.

    Rejected with 400 (a client bug) rather than silently ignored: accepting a
    malformed key would mean the caller believes it has replay protection when it
    does not.
    """
    if raw is None:
        raise BadRequest(f"{IDEMPOTENCY_HEADER} is required for this operation")
    candidate = raw.strip()
    if len(candidate) < MIN_KEY_LENGTH:
        raise BadRequest(f"{IDEMPOTENCY_HEADER} must be at least {MIN_KEY_LENGTH} characters")
    if len(candidate) > MAX_KEY_LENGTH:
        raise BadRequest(f"{IDEMPOTENCY_HEADER} must be at most {MAX_KEY_LENGTH} characters")
    if any(char not in _ALLOWED_KEY for char in candidate):
        raise BadRequest(f"{IDEMPOTENCY_HEADER} contains unsupported characters")
    return candidate


def anonymous_scope(*parts: str) -> uuid.UUID:
    """Deterministic scope id for a caller with no authenticated user.

    Login and OTP-request endpoints run before a user exists, yet they still need
    replay protection. A uuid5 over a namespaced digest gives a stable id for the
    same caller without storing an extra table: the caller is identified by
    whatever the endpoint chooses (for example a hashed client address plus the
    route), so two different callers cannot share a key namespace.
    """
    digest = sha256_hex("|".join(parts))
    return uuid.uuid5(uuid.NAMESPACE_URL, f"mokama:idempotency-scope:{digest}")


def canonical_body(body: Any) -> str:
    """Canonical JSON for fingerprinting: sorted keys, no insignificant space.

    A client that sends ``{"a":1,"b":2}`` and ``{"b":2,"a":1}`` means the same
    request and must not be told its key was reused.
    """
    if body is None:
        return ""
    try:
        return json.dumps(body, sort_keys=True, separators=(",", ":"), default=str)
    except (TypeError, ValueError):
        # Non-JSON bodies are fingerprinted by their repr; stable enough because
        # this only affects the conflict check, never execution.
        return repr(body)


def request_fingerprint(
    *,
    scope: uuid.UUID,
    method: str,
    route: str,
    path_params: dict[str, Any] | None = None,
    query: dict[str, Any] | None = None,
    body: Any = None,
) -> str:
    """SHA-256 over the canonical request identity (Part M8).

    Covers actor (``scope``), method, operation identity (``route`` template),
    path parameters, relevant query parameters and the body. Anything that
    changes what the operation *does* must change the hash, so that reusing a key
    for a genuinely different operation is caught rather than silently honoured.
    """
    material = "|".join(
        (
            str(scope),
            method.upper(),
            route,
            canonical_body(path_params or {}),
            canonical_body(query or {}),
            canonical_body(body),
        )
    )
    return sha256_hex(material)


def route_template(route_path: str) -> str:
    """Return the operation identity for ``route_path``.

    FastAPI exposes the templated path (``/api/v1/jobs/{job_id}/requests``) as
    ``request.scope["route"].path``. Storing the template instead of the concrete
    path means one key namespace per operation, while the concrete path still
    enters the fingerprint through ``path_params``.
    """
    return route_path


def _sanitise_headers(headers: dict[str, str] | None) -> dict[str, str]:
    """Keep only replayable headers.

    ``Set-Cookie`` carries a live session; replaying it would hand a second
    client someone else's authenticated cookie. ``WWW-Authenticate`` can embed a
    challenge that must be fresh.
    """
    if not headers:
        return {}
    return {
        name: value
        for name, value in headers.items()
        if name.lower() in REPLAYABLE_HEADERS and "\n" not in value and "\r" not in value
    }


class ReservationStore(Protocol):
    """The subset of :class:`IdempotencyStore` the dependency needs.

    A protocol (rather than the concrete class) so a future durable operation
    store can satisfy the same interface without duplicating the dependency.
    """

    async def reserve(self, **kwargs: Any) -> Reservation: ...

    async def complete(self, **kwargs: Any) -> bool: ...

    async def release(self, **kwargs: Any) -> bool: ...


class IdempotencyStore:
    """Postgres-backed reservation store.

    Every method takes an explicit session-like connection so the caller decides
    the transaction. ``reserve`` is passed its own short-lived transaction
    because it must commit *before* the business work runs - otherwise the
    reservation would be invisible to a concurrent twin and the whole mechanism
    collapses back into a pre-check.
    """

    __slots__ = ("_clock", "_settings")

    def __init__(self, settings: Settings, clock: Clock) -> None:
        self._settings = settings
        self._clock = clock

    # --- reservation ------------------------------------------------------
    async def reserve(
        self,
        session: Any,
        *,
        key: str,
        scope: uuid.UUID,
        route: str,
        request_hash: str,
    ) -> Reservation:
        """Atomically claim ``(scope, route, key)`` or classify the loser.

        Returns ACQUIRED with a fresh owner token, or REPLAY / IN_PROGRESS /
        CONFLICT describing why this request must not execute.
        """
        now = self._clock.now()
        owner = uuid.uuid4()
        lease_until = now + dt.timedelta(seconds=self._settings.idempotency_lease_seconds)
        expires_at = now + dt.timedelta(seconds=self._settings.idempotency_ttl_seconds)

        statement = (
            pg_insert(IdempotencyKey)
            .values(
                key=key,
                user_id=scope,
                route=route,
                request_hash=request_hash,
                state=STATE_IN_PROGRESS,
                owner_token=owner,
                attempt=0,
                created_at=now,
                lease_expires_at=lease_until,
                expires_at=expires_at,
            )
            .on_conflict_do_nothing(index_elements=["key", "user_id", "route"])
            .returning(IdempotencyKey.owner_token)
        )
        inserted = await session.execute(statement)
        if inserted.first() is not None:
            return Reservation(outcome=ReservationOutcome.ACQUIRED, owner_token=owner, attempt=0)

        # Lost the race (or the row already existed). Lock it so the state we
        # read cannot change underneath us while we decide.
        row = (
            await session.execute(
                select(IdempotencyKey)
                .where(
                    and_(
                        IdempotencyKey.key == key,
                        IdempotencyKey.user_id == scope,
                        IdempotencyKey.route == route,
                    )
                )
                .with_for_update()
            )
        ).scalar_one()

        if row.request_hash != request_hash:
            # Same key, different operation or body. Never retried: retrying
            # cannot succeed, and executing would apply a different mutation
            # under a key the client believes is bound to the first one.
            return Reservation(outcome=ReservationOutcome.CONFLICT, attempt=row.attempt)

        if row.state == STATE_COMPLETED:
            return Reservation(
                outcome=ReservationOutcome.REPLAY,
                attempt=row.attempt,
                response_status=row.response_status,
                response_body=row.response_body,
                response_headers=row.response_headers or {},
            )

        # In progress. Reclaim only if the previous owner's lease has expired -
        # an unexpired lease means the operation may still be running, and taking
        # it over could execute the business mutation twice.
        if row.lease_expires_at > now:
            return Reservation(outcome=ReservationOutcome.IN_PROGRESS, attempt=row.attempt)

        reclaimed_owner = uuid.uuid4()
        # Computed once, before the UPDATE runs: an ORM-synchronised UPDATE also
        # refreshes the in-session object, so reading ``row.attempt`` afterwards
        # would see the *new* value and the caller would be told attempt N+2.
        next_attempt = row.attempt + 1
        reclaimed = await session.execute(
            update(IdempotencyKey)
            .where(
                and_(
                    IdempotencyKey.key == key,
                    IdempotencyKey.user_id == scope,
                    IdempotencyKey.route == route,
                    # Fencing: only reclaim if nobody else reclaimed first.
                    IdempotencyKey.owner_token == row.owner_token,
                    IdempotencyKey.state == STATE_IN_PROGRESS,
                    IdempotencyKey.lease_expires_at <= now,
                )
            )
            .values(
                owner_token=reclaimed_owner,
                attempt=next_attempt,
                lease_expires_at=now
                + dt.timedelta(seconds=self._settings.idempotency_lease_seconds),
            )
            .returning(IdempotencyKey.attempt)
            # The WHERE clause is the authority on whether this owner may act;
            # the in-session copy of the row is not.
            .execution_options(synchronize_session=False)
        )
        claimed_attempt = reclaimed.scalar()
        if claimed_attempt is None:
            # Another request reclaimed it in the meantime.
            return Reservation(outcome=ReservationOutcome.IN_PROGRESS, attempt=row.attempt)
        logger.info(
            "idempotency_reservation_reclaimed",
            route=route,
            attempt=claimed_attempt,
        )
        return Reservation(
            outcome=ReservationOutcome.ACQUIRED,
            owner_token=reclaimed_owner,
            attempt=claimed_attempt,
        )

    # --- completion -------------------------------------------------------
    async def complete(
        self,
        session: Any,
        *,
        key: str,
        scope: uuid.UUID,
        route: str,
        owner_token: uuid.UUID,
        status_code: int,
        body: Any,
        headers: dict[str, str] | None = None,
    ) -> bool:
        """Store the replay record **inside the caller's transaction**.

        This must be called on the same session that performed the business
        mutation: the row update and the mutation then commit together, which is
        what makes "response stored" and "operation applied" the same event. If
        this returns ``False`` the caller has been fenced out (the reservation
        was reclaimed) and the business transaction must be rolled back.

        Returns ``True`` when the row was updated by this owner.
        """
        encoded, truncated = self._encode_body(body)
        if truncated:
            logger.warning("idempotency_body_not_replayable", route=route, reason="too_large")
            return False

        now = self._clock.now()
        result = await session.execute(
            update(IdempotencyKey)
            .where(
                and_(
                    IdempotencyKey.key == key,
                    IdempotencyKey.user_id == scope,
                    IdempotencyKey.route == route,
                    # The fencing condition. A stale owner matches zero rows.
                    IdempotencyKey.owner_token == owner_token,
                    IdempotencyKey.state == STATE_IN_PROGRESS,
                )
            )
            .values(
                state=STATE_COMPLETED,
                response_status=status_code,
                response_body=encoded,
                response_headers=_sanitise_headers(headers),
                completed_at=now,
            )
            .returning(IdempotencyKey.key)
        )
        return result.first() is not None

    async def release(
        self,
        session: Any,
        *,
        key: str,
        scope: uuid.UUID,
        route: str,
        owner_token: uuid.UUID,
    ) -> bool:
        """Delete the reservation after a failed attempt, **only if we own it**.

        Conditional on ``owner_token`` so a stale owner cannot delete a
        reservation that a healthy request has since reclaimed. Runs in its own
        transaction (the caller's has already rolled back), which is why it takes
        a session rather than relying on the caller's.
        """
        result = await session.execute(
            delete(IdempotencyKey).where(
                and_(
                    IdempotencyKey.key == key,
                    IdempotencyKey.user_id == scope,
                    IdempotencyKey.route == route,
                    IdempotencyKey.owner_token == owner_token,
                    IdempotencyKey.state == STATE_IN_PROGRESS,
                )
            )
        )
        return bool(result.rowcount)

    async def sweep_expired(self, session: Any, *, batch: int = 500) -> int:
        """Delete expired replay records.

        Only **completed, expired** rows are removed. An ``in_progress`` row is
        never swept even if its replay window elapsed, because deleting it while
        the owner may still commit would let the same key start a second
        operation. Stale in-progress rows are reclaimed by lease instead.
        """
        now = self._clock.now()
        result = await session.execute(
            text(
                """
                DELETE FROM idempotency_keys
                 WHERE (key, user_id, route) IN (
                    SELECT key, user_id, route
                      FROM idempotency_keys
                     WHERE state = :completed AND expires_at <= :now
                     LIMIT :batch
                    FOR UPDATE SKIP LOCKED
                 )
                """
            ),
            {"completed": STATE_COMPLETED, "now": now, "batch": batch},
        )
        return int(result.rowcount or 0)

    def _encode_body(self, body: Any) -> tuple[Any, bool]:
        """Serialise a response body for storage; report if it is too large."""
        if body is None:
            return None, False
        try:
            encoded: Any = json.loads(json.dumps(body, default=str))
            size = len(json.dumps(encoded))
        except (TypeError, ValueError):
            return None, True
        if size > self._settings.idempotency_max_response_bytes:
            return None, True
        return encoded, False


def describe_durable_key_contract() -> dict[str, str]:
    """Machine-readable statement of the credential/durable-key separation.

    Exposed so the contract can be asserted by a test and cited by Prompt 02+
    instead of living only in prose (see ``docs/DECISIONS.md`` D-01-05).
    """
    return {
        "http_idempotency_key": (
            "Temporary replay guard. Scoped by (scope, route, key). "
            "Expires after IDEMPOTENCY_TTL_SECONDS (24 h default) and is swept."
        ),
        "durable_operation_key": (
            "Business state owned by the operation's own table with a UNIQUE "
            "constraint. Never expires, never swept, never derived from an HTTP "
            "header. Prompt 02+ creates it; Prompt 01 must not."
        ),
        "guarantee": (
            "Expiring or deleting an HTTP idempotency record can never permit a "
            "second financial operation, because the operation's uniqueness is "
            "enforced by the operation table, not by this record."
        ),
    }


@dataclass
class ReplayResponse:
    """A stored response returned to a replayed request."""

    status_code: int
    body: Any
    headers: dict[str, str] = dataclasses.field(default_factory=dict)


async def wait_for_completion(
    store: IdempotencyStore,
    session_factory: Callable[[], Any],
    *,
    key: str,
    scope: uuid.UUID,
    route: str,
    request_hash: str,
    clock: Clock,
    deadline_seconds: float,
    poll_seconds: float,
) -> ReplayResponse | None:
    """Bounded wait for a twin request to finish, then give up.

    A concurrent identical request usually completes in milliseconds, so waiting
    briefly turns a spurious 409 into the correct replayed response. The wait is
    capped (``IDEMPOTENCY_WAIT_SECONDS``, 2 s default) so a slow or dead twin
    cannot hold a worker: after the deadline the caller gets
    ``IDEMPOTENCY_IN_PROGRESS`` with ``Retry-After``, which tells it exactly what
    to do.
    """
    started = clock.now()
    while True:
        elapsed = (clock.now() - started).total_seconds()
        if elapsed >= deadline_seconds:
            return None
        await clock.sleep(poll_seconds)
        async with session_factory() as session:
            reservation = await store.reserve(
                session,
                key=key,
                scope=scope,
                route=route,
                request_hash=request_hash,
            )
            # Commit *before* classifying. ``reserve`` reclaims an abandoned
            # reservation with an UPDATE, so returning without committing would
            # roll the reclaim back: the stale row would stay in_progress until
            # its lease lapsed again, and this loop would spin to the deadline
            # and answer 409 while nobody was actually working. The reclaim is
            # only real once it is committed.
            await session.commit()
        if reservation.outcome is ReservationOutcome.REPLAY:
            return ReplayResponse(
                status_code=reservation.response_status or 200,
                body=reservation.response_body,
                headers=reservation.response_headers or {},
            )
        if reservation.outcome is ReservationOutcome.CONFLICT:
            raise IdempotencyConflict()
        if reservation.acquired:
            # The previous owner vanished without completing, and *we* now own
            # the reservation. Relinquish it and let the caller's ordinary
            # acquire path (which generates its own owner token) run the work -
            # returning here would hand back a reservation nobody commits.
            assert reservation.owner_token is not None
            await _safe_release(
                store,
                session_factory,
                key=key,
                scope=scope,
                route=route,
                owner_token=reservation.owner_token,
            )
            return None


__all__ = [
    "IDEMPOTENCY_HEADER",
    "MIN_KEY_LENGTH",
    "REPLAYABLE_STATUS",
    "EndpointResult",
    "IdempotencyContext",
    "IdempotencyStore",
    "ReplayResponse",
    "Reservation",
    "ReservationOutcome",
    "ReservationStore",
    "anonymous_scope",
    "build_idempotency_context",
    "canonical_body",
    "describe_durable_key_contract",
    "relevant_query",
    "request_fingerprint",
    "resolve_scope",
    "route_template",
    "validate_key",
    "wait_for_completion",
]


# ===========================================================================
# FastAPI integration
# ===========================================================================
#
# PROMPT_01 item 8 asks for "a dependency that reads Idempotency-Key, stores key
# + request hash + response ... returns the stored response on replay". The
# dependency below is that, expressed so the caller keeps control of the
# transaction boundary - the business mutation and the stored response must
# commit together, so the dependency cannot open a transaction of its own and
# then hand the result back.


@dataclass(frozen=True, slots=True)
class EndpointResult:
    """What an idempotent operation returns.

    A small, explicit carrier rather than a ``Response``: the dependency must be
    able to persist the body, and a streaming response cannot be replayed.
    """

    status_code: int
    body: Any
    headers: dict[str, str] = dataclasses.field(default_factory=dict)


#: Query parameters that never change what an operation does, so they are
#: excluded from the fingerprint. Including a trace id or a cache buster would
#: make two genuinely identical requests hash differently and defeat replay.
_NON_SEMANTIC_QUERY: frozenset[str] = frozenset(
    {"request_id", "_", "cache_bust", "t", "ts", "timestamp"}
)


def relevant_query(query: dict[str, Any]) -> dict[str, Any]:
    """Fingerprint only the query parameters that affect the operation."""
    return {
        key: value
        for key, value in query.items()
        if key.lower() not in _NON_SEMANTIC_QUERY and key.lower() != "cursor"
    }


def resolve_scope(request: Any) -> uuid.UUID:
    """Determine the idempotency scope for a request.

    Order of preference:

    1. an authenticated principal placed on ``request.state`` by the auth
       dependency (Prompt 04+) - the user id;
    2. an explicit ``state.idempotency_scope`` set by a pre-auth endpoint that
       knows its own caller identity;
    3. an anonymous scope derived from the client address and the operation.

    Never the raw client address: it is PII, and it is not stable behind a NAT
    where many users share one address. The anonymous scope is a hash, and it is
    namespaced per route so two routes cannot share a key space.
    """
    state = getattr(request, "state", None)
    principal = getattr(state, "user_id", None) or getattr(state, "principal_id", None)
    if isinstance(principal, uuid.UUID):
        return principal
    if isinstance(principal, str) and principal:
        try:
            return uuid.UUID(principal)
        except ValueError:
            return uuid.uuid5(uuid.NAMESPACE_URL, f"mokama:principal:{principal}")

    explicit = getattr(state, "idempotency_scope", None)
    if isinstance(explicit, uuid.UUID):
        return explicit

    client = getattr(request, "client", None)
    host = getattr(client, "host", "") or "unknown"
    route = getattr(getattr(request, "scope", {}).get("route"), "path", "") or request.url.path
    return anonymous_scope(host, str(route))


class IdempotencyContext:
    """Everything a route needs to run one idempotent operation."""

    __slots__ = ("key", "request_hash", "route", "scope")

    def __init__(self, *, key: str, scope: uuid.UUID, route: str, request_hash: str) -> None:
        self.key = key
        self.scope = scope
        self.route = route
        self.request_hash = request_hash

    async def execute(
        self,
        *,
        store: IdempotencyStore,
        sessionmaker: Any,
        work: Callable[[Any], Awaitable[EndpointResult]],
        clock: Clock,
        settings: Settings,
    ) -> EndpointResult:
        """Run ``work`` at most once for this key.

        ``work`` receives the *transaction-bound* session and must perform the
        business mutation there. The dependency commits that transaction and the
        replay record together; see the module docstring for the crash matrix.
        """
        # Step 1: reserve in its own committed transaction, so a concurrent twin
        # can see the reservation. This is the whole point of the design.
        async with sessionmaker() as session:
            reservation = await store.reserve(
                session,
                key=self.key,
                scope=self.scope,
                route=self.route,
                request_hash=self.request_hash,
            )
            await session.commit()

        if reservation.outcome is ReservationOutcome.REPLAY:
            return EndpointResult(
                status_code=reservation.response_status or 200,
                body=reservation.response_body,
                headers=reservation.response_headers or {},
            )
        if reservation.outcome is ReservationOutcome.CONFLICT:
            raise IdempotencyConflict()
        if reservation.outcome is ReservationOutcome.IN_PROGRESS:
            replayed = await wait_for_completion(
                store,
                sessionmaker,
                key=self.key,
                scope=self.scope,
                route=self.route,
                request_hash=self.request_hash,
                clock=clock,
                deadline_seconds=settings.idempotency_wait_seconds,
                poll_seconds=settings.idempotency_poll_interval_seconds,
            )
            if replayed is not None:
                return EndpointResult(
                    status_code=replayed.status_code,
                    body=replayed.body,
                    headers=replayed.headers,
                )
            # Re-read: the twin may have reclaimed in the meantime.
            async with sessionmaker() as session:
                latest = await store.reserve(
                    session,
                    key=self.key,
                    scope=self.scope,
                    route=self.route,
                    request_hash=self.request_hash,
                )
                await session.commit()
            if latest.outcome is ReservationOutcome.REPLAY:
                return EndpointResult(
                    status_code=latest.response_status or 200,
                    body=latest.response_body,
                    headers=latest.response_headers or {},
                )
            if latest.outcome is ReservationOutcome.CONFLICT:
                raise IdempotencyConflict()
            if latest.outcome is not ReservationOutcome.ACQUIRED:
                raise IdempotencyInProgress(
                    retry_after=max(1, int(settings.idempotency_wait_seconds) or 1)
                )
            reservation = latest

        assert reservation.owner_token is not None
        owner_token = reservation.owner_token

        try:
            async with sessionmaker() as session, session.begin():
                result = await work(session)
                if result.status_code in REPLAYABLE_STATUS:
                    stored = await store.complete(
                        session,
                        key=self.key,
                        scope=self.scope,
                        route=self.route,
                        owner_token=owner_token,
                        status_code=result.status_code,
                        body=result.body,
                        headers=result.headers,
                    )
                    if not stored:
                        # Fenced out *or* the body was too large to replay.
                        # Either way this key cannot promise "exactly once", so
                        # the mutation must not commit: the reclaimer may already
                        # have applied the same operation, and a replay would
                        # return a response we never stored.
                        raise IdempotencyInProgress(
                            details={
                                "reason": "reservation_not_storable",
                                "status_code": result.status_code,
                            }
                        )
                else:
                    # Not a replay-eligible class: the operation itself failed.
                    # The caller's mutation must NOT commit. Releasing the row
                    # inside this transaction would commit on block exit and take
                    # the business writes with it, so the client could retry a key
                    # that had already applied its side effects. Undo the
                    # transaction here instead; the release happens below, in its
                    # own transaction, once nothing is pending.
                    await session.rollback()
            if result.status_code not in REPLAYABLE_STATUS:
                # A failed operation is not a replayable result: record nothing,
                # release the reservation so the client can retry the same key
                # after fixing the request, and return the error unchanged.
                await _safe_release(
                    store,
                    sessionmaker,
                    key=self.key,
                    scope=self.scope,
                    route=self.route,
                    owner_token=owner_token,
                )
            return result
        except BaseException:
            # Release conditionally, in a fresh transaction: the business
            # transaction has already rolled back, and a stale owner must not
            # delete a healthy reservation (the WHERE matches owner_token).
            await _safe_release(
                store,
                sessionmaker,
                key=self.key,
                scope=self.scope,
                route=self.route,
                owner_token=owner_token,
            )
            raise


async def _safe_release(
    store: IdempotencyStore,
    sessionmaker: Any,
    *,
    key: str,
    scope: uuid.UUID,
    route: str,
    owner_token: uuid.UUID,
) -> None:
    """Release a reservation without masking the original failure."""
    try:
        async with sessionmaker() as session:
            await store.release(session, key=key, scope=scope, route=route, owner_token=owner_token)
            await session.commit()
    except Exception:  # pragma: no cover - release is best effort
        logger.warning("idempotency_release_failed", route=route)


def build_idempotency_context(request: Any, *, key: str | None, body: Any) -> IdempotencyContext:
    """Build the context from an incoming request.

    ``route`` is the FastAPI template (``/api/v1/jobs/{job_id}/requests``), which
    is the operation identity; the concrete path still enters the fingerprint via
    ``path_params``, so reusing a key against a different resource id is caught by
    the hash comparison rather than by the key lookup.
    """
    validated = validate_key(key)
    scope = resolve_scope(request)
    route_ref = request.scope.get("route")
    route = getattr(route_ref, "path", None) or request.url.path
    fingerprint = request_fingerprint(
        scope=scope,
        method=request.method,
        route=route,
        path_params=dict(request.path_params),
        query=relevant_query(dict(request.query_params)),
        body=body,
    )
    return IdempotencyContext(
        key=validated, scope=scope, route=route_template(route), request_hash=fingerprint
    )
