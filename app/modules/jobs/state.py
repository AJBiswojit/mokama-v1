"""The one job state machine (Part E2, Prompt 10 scope).

Binding rule from Part E: *every* transition is one function that locks the row,
checks the current state and the actor, applies the change, writes an immutable
``job_status_events`` row, schedules or cancels timers and writes the outbox
intent — all inside the caller's transaction. No other module may update
``jobs.status`` directly.

Prompt 10 owns exactly four edges::

    (none) -> OPEN                     employer create (publication)
    OPEN   -> OPEN                     authorized employer edit
    OPEN   -> CANCELLED                authorized employer cancellation
    OPEN   -> EXPIRED                  JOB_EXPIRE scheduler handler

Prompt 12 adds the request and RECORD_ONLY booking edges to the *same* table
(never a second job-state system)::

    OPEN             -> REQUEST_PENDING             employer sends a request
    REQUEST_PENDING  -> OPEN                        request rejected/withdrawn/
                                                    expired while reopening is valid
    REQUEST_PENDING  -> EXPIRED                     ...while it is not
                                                    (the first shift has begun)
    REQUEST_PENDING  -> BOOKED                      RECORD_ONLY acceptance
    REQUEST_PENDING  -> CANCELLED                   employer cancels with a pending
                                                    request (withdrawn atomically)

Every other edge in Part E2 belongs to a later prompt (14 funding, 15/16 work
execution, 17 disputes, 18 moderation). Those edges are declared here as *owned
elsewhere* so that:

* a caller cannot reach them through this module, and
* the refusal is an explicit, documented forward boundary rather than a
  mysterious ``KeyError`` — and never a stub that pretends to succeed.

``REQUEST_PENDING -> ACCEPTED_AWAITING_FUNDING`` is the binding ESCROW edge and
is deliberately *not* executable: Prompt 12 refuses live ESCROW acceptance until
Prompts 13-14 provide the funding-confirmation, reservation-release and
lifecycle handlers (D-12-05).
"""

from __future__ import annotations

import enum
import uuid
from dataclasses import dataclass
from typing import Final

from app.core.errors import InvalidStateTransition
from app.db.models.enums import JobStatus

#: Statuses this module may produce or consume.
OPEN: Final[str] = JobStatus.OPEN.value
CANCELLED: Final[str] = JobStatus.CANCELLED.value
EXPIRED: Final[str] = JobStatus.EXPIRED.value


class JobActorKind(enum.StrEnum):
    """Who initiated a transition (persisted as ``job_status_events.actor_type``)."""

    EMPLOYER = "employer"
    WORKER = "worker"
    SYSTEM = "system"
    # Prompt 18 (D-18-B): administrators force-close bookings through their own
    # edges. ``admin`` was already a valid ``WorkActor`` value in the schema,
    # so this needs no migration.
    ADMIN = "admin"


class Transition(enum.StrEnum):
    """Stable transition identifiers, also used in durable occurrence keys."""

    CREATE = "create"
    EDIT = "edit"
    CANCEL = "cancel"
    EXPIRE = "expire"
    # --- Prompt 12 additions ------------------------------------------------
    REQUEST_SEND = "request_send"
    REQUEST_CLOSE = "request_close"
    REQUEST_EXPIRE = "request_expire"
    RECORD_ONLY_BOOK = "record_only_book"
    ESCROW_ACCEPT = "escrow_accept"
    ESCROW_BOOK = "escrow_book"
    FUNDING_EXPIRE = "funding_expire"
    # --- Prompt 15 additions ------------------------------------------------
    WORK_START = "work_start"
    WORK_COMPLETE = "work_complete"
    REOPEN = "reopen"
    # --- Prompt 18 addition (D-18-B) ---------------------------------------
    ADMIN_FORCE_CLOSE = "admin_force_close"


@dataclass(frozen=True, slots=True)
class Edge:
    """One authorized edge: the actor kinds and prompts that may take it."""

    transition: Transition
    from_status: str | None
    to_status: str
    actors: frozenset[JobActorKind]
    owner_prompt: str
    note: str = ""


#: The complete Prompt 10 edge set. Presence here *is* the authorization table.
PROMPT_10_EDGES: Final[tuple[Edge, ...]] = (
    Edge(Transition.CREATE, None, OPEN, frozenset({JobActorKind.EMPLOYER}), "10"),
    Edge(Transition.EDIT, OPEN, OPEN, frozenset({JobActorKind.EMPLOYER}), "10"),
    Edge(Transition.CANCEL, OPEN, CANCELLED, frozenset({JobActorKind.EMPLOYER}), "10"),
    Edge(Transition.EXPIRE, OPEN, EXPIRED, frozenset({JobActorKind.SYSTEM}), "10"),
)

#: The complete Prompt 12 edge set, appended to the same machine (D-12-03).
#: ``REQUEST_CLOSE`` and ``REQUEST_EXPIRE`` share the ``REQUEST_PENDING -> OPEN``
#: and ``REQUEST_PENDING -> EXPIRED`` outcomes respectively; the caller picks the
#: transition that matches the *current* job validity, never both.
PROMPT_12_EDGES: Final[tuple[Edge, ...]] = (
    Edge(
        Transition.REQUEST_SEND,
        OPEN,
        JobStatus.REQUEST_PENDING.value,
        frozenset({JobActorKind.EMPLOYER}),
        "12",
    ),
    Edge(
        Transition.REQUEST_CLOSE,
        JobStatus.REQUEST_PENDING.value,
        OPEN,
        frozenset({JobActorKind.EMPLOYER, JobActorKind.SYSTEM}),
        "12",
    ),
    Edge(
        Transition.REQUEST_EXPIRE,
        JobStatus.REQUEST_PENDING.value,
        EXPIRED,
        frozenset({JobActorKind.SYSTEM}),
        "12",
    ),
    Edge(
        Transition.RECORD_ONLY_BOOK,
        JobStatus.REQUEST_PENDING.value,
        JobStatus.BOOKED.value,
        frozenset({JobActorKind.EMPLOYER}),
        "12",
    ),
    Edge(
        Transition.CANCEL,
        JobStatus.REQUEST_PENDING.value,
        CANCELLED,
        frozenset({JobActorKind.EMPLOYER}),
        "12",
    ),
)

PROMPT_14_EDGES: Final[tuple[Edge, ...]] = (
    Edge(
        Transition.ESCROW_ACCEPT,
        JobStatus.REQUEST_PENDING.value,
        JobStatus.ACCEPTED_AWAITING_FUNDING.value,
        frozenset({JobActorKind.WORKER}),
        "14",
    ),
    Edge(
        Transition.ESCROW_BOOK,
        JobStatus.ACCEPTED_AWAITING_FUNDING.value,
        JobStatus.BOOKED.value,
        frozenset({JobActorKind.SYSTEM}),
        "14",
    ),
    Edge(
        Transition.FUNDING_EXPIRE,
        JobStatus.ACCEPTED_AWAITING_FUNDING.value,
        OPEN,
        frozenset({JobActorKind.SYSTEM}),
        "14",
    ),
    Edge(
        Transition.FUNDING_EXPIRE,
        JobStatus.ACCEPTED_AWAITING_FUNDING.value,
        EXPIRED,
        frozenset({JobActorKind.SYSTEM}),
        "14",
    ),
    Edge(
        Transition.CANCEL,
        JobStatus.ACCEPTED_AWAITING_FUNDING.value,
        CANCELLED,
        frozenset({JobActorKind.EMPLOYER, JobActorKind.WORKER}),
        "14",
    ),
    Edge(
        Transition.CANCEL,
        JobStatus.BOOKED.value,
        CANCELLED,
        frozenset({JobActorKind.EMPLOYER, JobActorKind.WORKER, JobActorKind.SYSTEM}),
        "14",
    ),
    Edge(
        Transition.CANCEL,
        JobStatus.IN_PROGRESS.value,
        CANCELLED,
        frozenset({JobActorKind.EMPLOYER, JobActorKind.WORKER, JobActorKind.SYSTEM}),
        "14",
    ),
)

#: The complete Prompt 15 edge set, appended to the same machine. Work
#: execution starts a booked listing exactly once (first recorded arrival),
#: completes it exactly once (every unit of the live assignment terminal and
#: settled), and reopens it only from BOOKED/IN_PROGRESS when a verified
#: no-show decision supersedes the remaining unworked dates (owner C9/C10).
PROMPT_15_EDGES: Final[tuple[Edge, ...]] = (
    Edge(
        Transition.WORK_START,
        JobStatus.BOOKED.value,
        JobStatus.IN_PROGRESS.value,
        frozenset({JobActorKind.WORKER, JobActorKind.SYSTEM}),
        "15",
    ),
    Edge(
        Transition.WORK_COMPLETE,
        JobStatus.BOOKED.value,
        JobStatus.COMPLETED.value,
        frozenset({JobActorKind.SYSTEM}),
        "15",
    ),
    Edge(
        Transition.WORK_COMPLETE,
        JobStatus.IN_PROGRESS.value,
        JobStatus.COMPLETED.value,
        frozenset({JobActorKind.SYSTEM}),
        "15",
    ),
    Edge(
        Transition.REOPEN,
        JobStatus.BOOKED.value,
        OPEN,
        frozenset({JobActorKind.EMPLOYER, JobActorKind.SYSTEM}),
        "15",
    ),
    Edge(
        Transition.REOPEN,
        JobStatus.IN_PROGRESS.value,
        OPEN,
        frozenset({JobActorKind.EMPLOYER, JobActorKind.SYSTEM}),
        "15",
    ),
)

#: Prompt 18 admin force-close edges (D-18-B). Deliberately a *separate*
#: transition from ``CANCEL``: an administrator is neither the employer nor
#: the worker, so reusing the employer/worker cancel edges would misattribute
#: the actor in history and in the settlement audit. Only booked-state jobs
#: with a live assignment may be force-closed; settlement (or its refusal)
#: is owned by ``payments.cancellation``.
PROMPT_18_EDGES: Final[tuple[Edge, ...]] = (
    Edge(
        Transition.ADMIN_FORCE_CLOSE,
        OPEN,
        CANCELLED,
        frozenset({JobActorKind.ADMIN}),
        "18",
    ),
    Edge(
        Transition.ADMIN_FORCE_CLOSE,
        JobStatus.REQUEST_PENDING.value,
        CANCELLED,
        frozenset({JobActorKind.ADMIN}),
        "18",
    ),
    Edge(
        Transition.ADMIN_FORCE_CLOSE,
        JobStatus.ACCEPTED_AWAITING_FUNDING.value,
        CANCELLED,
        frozenset({JobActorKind.ADMIN}),
        "18",
    ),
    Edge(
        Transition.ADMIN_FORCE_CLOSE,
        JobStatus.BOOKED.value,
        CANCELLED,
        frozenset({JobActorKind.ADMIN}),
        "18",
    ),
    Edge(
        Transition.ADMIN_FORCE_CLOSE,
        JobStatus.IN_PROGRESS.value,
        CANCELLED,
        frozenset({JobActorKind.ADMIN}),
        "18",
    ),
)

#: Every executable edge, in one place. ``edge_for`` resolves against this.
ALL_EDGES: Final[tuple[Edge, ...]] = (
    PROMPT_10_EDGES + PROMPT_12_EDGES + PROMPT_14_EDGES + PROMPT_15_EDGES + PROMPT_18_EDGES
)

_BY_KEY: Final[dict[tuple[Transition, str | None, str], Edge]] = {
    (edge.transition, edge.from_status, edge.to_status): edge for edge in ALL_EDGES
}

#: Part E2 edges owned by later prompts. Declared so refusals are explicit and
#: greppable; nothing here is executable, scheduled or reported as successful.
FUTURE_EDGES: Final[tuple[tuple[str, str, str], ...]] = (
    (JobStatus.IN_PROGRESS.value, JobStatus.DISPUTED.value, "17"),
    (JobStatus.BOOKED.value, JobStatus.DISPUTED.value, "17"),
    (JobStatus.DISPUTED.value, JobStatus.IN_PROGRESS.value, "17"),
    (JobStatus.DISPUTED.value, JobStatus.COMPLETED.value, "17"),
    (JobStatus.DISPUTED.value, CANCELLED, "17"),
)


def edge_for(transition: Transition, current: str | None, target: str | None = None) -> Edge:
    """Return the authorized edge, or refuse with a documented reason.

    The refusal distinguishes "this module never performs that transition"
    (a programming error or future-prompt call) from "the job is not in a state
    that allows this transition" (a normal client conflict). Prompt 12 edges are
    resolved from the same table, so an ESCROW-only edge such as
    ``REQUEST_PENDING -> ACCEPTED_AWAITING_FUNDING`` is refused with its owner
    prompt instead of being silently reachable.
    """
    for candidate in ALL_EDGES:
        if (
            candidate.transition is transition
            and (target is None or candidate.to_status == target)
            and (
                candidate.from_status == current
                or (candidate.from_status is None and current is None)
            )
        ):
            return candidate
    future = next(
        (
            owner
            for from_status, to_status, owner in FUTURE_EDGES
            if from_status == current
            and (
                to_status in {edge.to_status for edge in ALL_EDGES if edge.transition is transition}
                or to_status == _target_for(transition)
            )
        ),
        None,
    )
    details: dict[str, object] = {
        "reason": "invalid_state_transition",
        "current_status": current,
        "transition": transition.value,
        "target_status": _target_for(transition),
    }
    if future is not None:
        details["owner_prompt"] = future
        details["boundary"] = "future_prompt_owned"
    raise InvalidStateTransition(details=details)


def _target_for(transition: Transition) -> str:
    return {
        Transition.CREATE: OPEN,
        Transition.EDIT: OPEN,
        Transition.CANCEL: CANCELLED,
        Transition.EXPIRE: EXPIRED,
        Transition.REQUEST_SEND: JobStatus.REQUEST_PENDING.value,
        Transition.REQUEST_CLOSE: OPEN,
        Transition.REQUEST_EXPIRE: EXPIRED,
        Transition.RECORD_ONLY_BOOK: JobStatus.BOOKED.value,
        Transition.ESCROW_ACCEPT: JobStatus.ACCEPTED_AWAITING_FUNDING.value,
        Transition.ESCROW_BOOK: JobStatus.BOOKED.value,
        Transition.FUNDING_EXPIRE: OPEN,
        Transition.WORK_START: JobStatus.IN_PROGRESS.value,
        Transition.WORK_COMPLETE: JobStatus.COMPLETED.value,
        Transition.REOPEN: OPEN,
        Transition.ADMIN_FORCE_CLOSE: CANCELLED,
    }[transition]


def occurrence_key(transition: Transition, job_id: uuid.UUID, discriminator: str) -> str:
    """Durable occurrence identity for one authorized business operation.

    Stable and caller-independent: replaying the same logical operation derives
    the same key, so the unique index rejects a second history row instead of
    inventing one. A random identifier is never used.
    """
    if not discriminator or len(discriminator) > 120:
        raise ValueError("occurrence discriminator must be 1-120 characters")
    return f"job:{job_id}:{transition.value}:{discriminator}"


__all__ = [
    "ALL_EDGES",
    "CANCELLED",
    "EXPIRED",
    "FUTURE_EDGES",
    "OPEN",
    "PROMPT_10_EDGES",
    "PROMPT_12_EDGES",
    "PROMPT_14_EDGES",
    "PROMPT_15_EDGES",
    "PROMPT_18_EDGES",
    "Edge",
    "JobActorKind",
    "Transition",
    "edge_for",
    "occurrence_key",
]
