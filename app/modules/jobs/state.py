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

Every other edge in Part E2 belongs to a later prompt (11 requests, 12 booking,
14 funding, 15/16 work execution, 17 disputes, 18 moderation). Those edges are
declared here as *owned elsewhere* so that:

* a caller cannot reach them through this module, and
* the refusal is an explicit, documented forward boundary rather than a
  mysterious ``KeyError`` — and never a stub that pretends to succeed.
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
    SYSTEM = "system"


class Transition(enum.StrEnum):
    """Stable transition identifiers, also used in durable occurrence keys."""

    CREATE = "create"
    EDIT = "edit"
    CANCEL = "cancel"
    EXPIRE = "expire"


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

_BY_KEY: Final[dict[tuple[Transition, str | None, str], Edge]] = {
    (edge.transition, edge.from_status, edge.to_status): edge for edge in PROMPT_10_EDGES
}

#: Part E2 edges owned by later prompts. Declared so refusals are explicit and
#: greppable; nothing here is executable, scheduled or reported as successful.
FUTURE_EDGES: Final[tuple[tuple[str, str, str], ...]] = (
    (OPEN, JobStatus.REQUEST_PENDING.value, "11/12"),
    (JobStatus.REQUEST_PENDING.value, JobStatus.ACCEPTED_AWAITING_FUNDING.value, "12"),
    (JobStatus.REQUEST_PENDING.value, OPEN, "11/12"),
    (JobStatus.ACCEPTED_AWAITING_FUNDING.value, JobStatus.BOOKED.value, "14"),
    (JobStatus.ACCEPTED_AWAITING_FUNDING.value, OPEN, "14"),
    (JobStatus.BOOKED.value, JobStatus.IN_PROGRESS.value, "15/16"),
    (JobStatus.BOOKED.value, OPEN, "15"),
    (JobStatus.BOOKED.value, CANCELLED, "14"),
    (JobStatus.IN_PROGRESS.value, JobStatus.COMPLETED.value, "15/16"),
    (JobStatus.IN_PROGRESS.value, JobStatus.DISPUTED.value, "17"),
    (JobStatus.BOOKED.value, JobStatus.DISPUTED.value, "17"),
    (JobStatus.DISPUTED.value, JobStatus.IN_PROGRESS.value, "17"),
    (JobStatus.DISPUTED.value, JobStatus.COMPLETED.value, "17"),
    (JobStatus.DISPUTED.value, CANCELLED, "17"),
    (JobStatus.REQUEST_PENDING.value, CANCELLED, "12"),
    (JobStatus.ACCEPTED_AWAITING_FUNDING.value, CANCELLED, "14"),
)


def edge_for(transition: Transition, current: str | None) -> Edge:
    """Return the authorized edge, or refuse with a documented reason.

    The refusal distinguishes "this module never performs that transition"
    (a programming error or future-prompt call) from "the job is not in a state
    that allows this Prompt 10 transition" (a normal client conflict).
    """
    for candidate in PROMPT_10_EDGES:
        if candidate.transition is transition and (
            candidate.from_status == current or (candidate.from_status is None and current is None)
        ):
            return candidate
    future = next(
        (
            owner
            for from_status, to_status, owner in FUTURE_EDGES
            if from_status == current
            and (
                to_status
                in {edge.to_status for edge in PROMPT_10_EDGES if edge.transition is transition}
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
    "CANCELLED",
    "EXPIRED",
    "FUTURE_EDGES",
    "OPEN",
    "PROMPT_10_EDGES",
    "Edge",
    "JobActorKind",
    "Transition",
    "edge_for",
    "occurrence_key",
]
