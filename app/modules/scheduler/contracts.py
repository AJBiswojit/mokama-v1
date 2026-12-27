"""Typed execution contracts for the Prompt 09 scheduler (Parts E11 and M8).

Two handler execution modes exist:

``TRANSACTIONAL`` (Mode A)
    The handler runs inside one owning :class:`~app.core.uow.UnitOfWork`. The
    lock-order contract is binding: the handler acquires its business row locks
    first (Part M8 order: job -> assignment -> request -> work unit ->
    tranche/capture -> operation -> dispute) and only then calls
    :meth:`HandlerContext.fence`, which locks the scheduled-action row and
    verifies current ownership. Business producers likewise touch
    ``scheduled_actions`` after their business locks, so every transaction
    acquires business rows before action rows and no systematic lock-order
    inversion exists. Fence validation, the business transition, mandatory
    audit, outbox intents and action completion commit together: an accepted
    business effect can never be orphaned by a lost acknowledgement.

``SELF_MANAGED`` (Mode B)
    The handler owns its transactions (only justified for provably replay-safe
    work such as ``HONOUR_VERIFY``). Duplicate invocation after a crash or
    lease loss is permitted and must not create duplicate logical effects.
    Completion is recorded later in a separate fenced transaction; a rejected
    completion leaves the already-committed effect intact and observable.

Due does not mean authorized: every handler revalidates live business state
before any transition, and an obsolete action completes as an explicit safe
no-op. Unknown action types fail observably and are never marked successful.
"""

from __future__ import annotations

import datetime as dt
import enum
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from app.core.clock import Clock
from app.core.uow import TransactionSession
from app.db.models.trust_ops import ScheduledAction

#: Binding Part E11 retry schedule: failure 1..5 delays, then terminal on the
#: sixth failed claim. No jitter (approved decision g).
RETRY_DELAYS_SECONDS: tuple[int, int, int, int, int] = (30, 120, 600, 3600, 3600)

#: Binding Part E11 attempt budget: six durable claims, then terminal failure.
MAX_ATTEMPTS: int = 6


def retry_delay_seconds(attempts: int) -> int:
    """Delay before the next claim after ``attempts`` consumed attempts."""
    if attempts <= 0:
        return RETRY_DELAYS_SECONDS[0]
    return RETRY_DELAYS_SECONDS[min(attempts, len(RETRY_DELAYS_SECONDS)) - 1]


def failure_class_for(exc: BaseException) -> FailureClass:
    """Classify a handler exception per Prompt 09 section 14.

    - explicit :class:`TerminalFailureError` carries its own class;
    - :class:`UnknownActionTypeError` is an unsupported handler;
    - payload-shape errors (``ValueError``/``KeyError``) are invalid payloads;
    - stale claims and everything else are retryable infrastructure, since the
      attempt budget (not the classifier) provides the terminal bound.
    """
    if isinstance(exc, TerminalFailureError):
        return exc.failure_class
    if isinstance(exc, UnknownActionTypeError):
        return FailureClass.UNSUPPORTED_HANDLER
    if isinstance(exc, (ValueError, KeyError)):
        return FailureClass.INVALID_PAYLOAD
    return FailureClass.RETRYABLE_INFRA


class FailureClass(enum.StrEnum):
    """Mandatory failure classification (Prompt 09 section 14)."""

    RETRYABLE_INFRA = "retryable_infra"
    INVALID_PAYLOAD = "invalid_payload"
    UNSUPPORTED_HANDLER = "unsupported_handler"
    OBSOLETE = "obsolete"
    DEFINITIVE_REJECTION = "definitive_rejection"
    UNCERTAIN_EXTERNAL = "uncertain_external"
    EXHAUSTED = "exhausted"


#: Failure classes that terminate immediately without consuming further claims.
TERMINAL_CLASSES: frozenset[FailureClass] = frozenset(
    {
        FailureClass.INVALID_PAYLOAD,
        FailureClass.UNSUPPORTED_HANDLER,
        FailureClass.DEFINITIVE_REJECTION,
        FailureClass.UNCERTAIN_EXTERNAL,
    }
)


class SchedulerError(Exception):
    """Base class for scheduler contract violations."""


class ActionConflictError(SchedulerError):
    """A different payload was scheduled under an existing durable identity."""


class UnknownActionTypeError(SchedulerError):
    """Only allowlisted action types from the timer manifest may be used."""


class RetryableInfraError(SchedulerError):
    """Transient infrastructure failure; the claim is retried with backoff."""


class TerminalFailureError(SchedulerError):
    """Definitive failure; the action fails immediately with a failure class."""

    def __init__(self, failure_class: FailureClass, detail: str) -> None:
        super().__init__(detail)
        self.failure_class = failure_class
        self.detail = detail


class StaleClaimError(SchedulerError):
    """This execution is no longer the current owner of the action.

    Raised by fence validation. The caller aborts without writing anything:
    a stale worker must not overwrite current action state.
    """


class CancelResult(enum.StrEnum):
    """Deterministic cancel outcomes (never claim a cancel that did not happen)."""

    CANCELLED = "cancelled"
    ALREADY_CANCELLED = "already_cancelled"
    SUPERSEDED = "superseded"
    REFUSED_COMPLETED = "refused_completed"
    REFUSED_FAILED = "refused_failed"


@dataclass(frozen=True, slots=True)
class Claim:
    """One durable claim: identity plus the lease/fencing evidence to verify."""

    action_id: Any
    action_type: str
    entity_type: str
    entity_id: Any
    logical_key: str
    payload: dict[str, Any]
    lease_token: Any
    fencing_token: int
    attempts: int
    original_run_at: dt.datetime
    state: dict[str, Any] = field(default_factory=dict)
    """Replay-stable state map persisted per business operation (Mode B)."""


@dataclass(frozen=True, slots=True)
class HandlerResult:
    """Outcome recorded in the owning transaction (Mode A) or after run (B)."""

    result: dict[str, Any] | None = None
    noop: bool = False


@dataclass
class HandlerContext:
    """Mode A execution context: one caller-owned transaction, business locks
    acquired first, then :meth:`fence`, then the transition."""

    session: TransactionSession
    claim: Claim
    clock: Clock
    #: Optional typed business-settings reader for handlers whose policy bounds
    #: are operator-tunable (Prompt 10 ``JOB_EXPIRE`` idle interval). Handlers
    #: must tolerate ``None`` by falling back to the registry default, so the
    #: Prompt 09 behaviour of every existing handler is unchanged.
    settings: Any = None
    _fenced: bool = field(default=False, init=False, repr=False)
    _fenced_row: ScheduledAction | None = field(default=None, init=False, repr=False)

    @property
    def fenced(self) -> bool:
        return self._fenced

    @property
    def fenced_row(self) -> ScheduledAction | None:
        return self._fenced_row

    async def fence(self) -> ScheduledAction:
        """Lock the action row and verify this claim is still current.

        Validates running state, lease token, fencing token, lease validity and
        cancellation/supersession status. Must be called after business row
        locks and before any mutation. Raises :class:`StaleClaimError` otherwise.
        """
        from app.modules.scheduler import repository

        row = await repository.lock_action(self.session, self.claim.action_id)
        now = self.clock.now()
        if (
            row is None
            or row.status != "running"
            or row.lease_token != self.claim.lease_token
            or row.fencing_token != self.claim.fencing_token
            or row.lease_expires_at is None
            or row.lease_expires_at <= now
            or row.cancelled_at is not None
            or row.superseded_by is not None
        ):
            raise StaleClaimError(f"stale claim for {self.claim.action_type}")
        self._fenced = True
        self._fenced_row = row
        return row

    def done(self, **result: Any) -> HandlerResult:
        return HandlerResult(result=result or None)

    def noop(self, note: str) -> HandlerResult:
        return HandlerResult(result={"noop": note}, noop=True)


@dataclass
class SelfManagedContext:
    """Mode B execution context (replay-safe handlers only).

    ``state`` is the durable replay-stable state map: it is persisted with the
    action on every completion *and* every retryable failure, so a crashed run
    resumes without repeating already-completed business operations. Handlers
    mark each operation done with :meth:`mark_done` keyed by a deterministic
    identity for that operation (e.g. a finding content hash).
    """

    claim: Claim
    clock: Clock
    sessions: Any  # async_sessionmaker[AsyncSession]
    renew: Callable[[], Awaitable[bool]]
    """Bounded fenced lease renewal: True only when this claim is still current."""
    settings: Any = None

    @property
    def state(self) -> dict[str, Any]:
        return self.claim.state

    def is_done(self, operation_key: str) -> bool:
        return operation_key in self.state.get("done_operations", {})

    def mark_done(self, operation_key: str, **evidence: Any) -> None:
        """Record one completed business operation in the replay state map."""
        done = self.state.setdefault("done_operations", {})
        done[operation_key] = evidence or True


ModeAHandler = Callable[[HandlerContext], Awaitable[HandlerResult]]
ModeBHandler = Callable[[SelfManagedContext], Awaitable[HandlerResult]]


class HandlerMode(enum.StrEnum):
    TRANSACTIONAL = "transactional"
    SELF_MANAGED = "self_managed"


@dataclass(frozen=True)
class Handler:
    action_type: str
    mode: HandlerMode
    run: ModeAHandler | ModeBHandler
    description: str = ""


class HandlerRegistry:
    """Typed registry keyed by stable allowlisted action identifiers.

    Only the production registry (built by ``handlers.py``) is consulted by the
    worker. Tests may build private registries with synthetic handlers; those
    never leak into production execution.
    """

    def __init__(self, name: str) -> None:
        self.name = name
        self._handlers: dict[str, Handler] = {}

    def register(self, handler: Handler) -> None:
        if handler.action_type in self._handlers:
            raise SchedulerError(f"duplicate handler for {handler.action_type}")
        self._handlers[handler.action_type] = handler

    def get(self, action_type: str) -> Handler | None:
        return self._handlers.get(action_type)

    def action_types(self) -> frozenset[str]:
        return frozenset(self._handlers)

    def describe(self) -> dict[str, str]:
        return {name: handler.mode.value for name, handler in sorted(self._handlers.items())}
