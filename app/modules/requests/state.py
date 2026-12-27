"""The two lifecycles Prompt 12 owns, declared once (Part E3, Part M1).

Prompt 12 does **not** add a third employment-state framework. It extends the
existing Prompt 10 job state machine (see :mod:`app.modules.jobs.state`, which
owns the edge table) and declares the job-request lifecycle here, because a
request is the only business row whose whole lifecycle is this prompt's:

    PENDING -> ACCEPTED     the requested worker accepts a live offer
    PENDING -> REJECTED     the requested worker declines a live offer
    PENDING -> WITHDRAWN    the owning employer withdraws a live offer
    PENDING -> EXPIRED      REQUEST_EXPIRE handler, or read-time expiry

Terminal states are immutable. Nothing in this module writes: it is the single
authorization table that the service and the tests read, so an unapproved pair
cannot be reached by accident and a later prompt's edge is refused by name.

Booking assignments and reservations are *created* here but their later
transitions belong to Prompts 13-16; those edges are declared as owned
elsewhere so a caller gets an explicit boundary instead of a silent success.
"""

from __future__ import annotations

import enum
import uuid
from dataclasses import dataclass
from typing import Final

from app.core.errors import InvalidStateTransition
from app.db.models.enums import AssignmentStatus, JobRequestStatus

# --- job-request lifecycle ---------------------------------------------------

PENDING: Final[str] = JobRequestStatus.PENDING.value
ACCEPTED: Final[str] = JobRequestStatus.ACCEPTED.value
REJECTED: Final[str] = JobRequestStatus.REJECTED.value
WITHDRAWN: Final[str] = JobRequestStatus.WITHDRAWN.value
EXPIRED: Final[str] = JobRequestStatus.EXPIRED.value

#: The three terminal, non-answering outcomes. None of them is a worker response
#: and none of them produces an Honour event (Part M6 fairness, D-12-02).
TERMINAL_STATES: Final[frozenset[str]] = frozenset({ACCEPTED, REJECTED, WITHDRAWN, EXPIRED})

#: Outcomes that count as an *answered* request for response statistics.
ANSWERED_STATES: Final[frozenset[str]] = frozenset({ACCEPTED, REJECTED})


class RequestActor(enum.StrEnum):
    """Who initiated a request transition (``job_requests`` has no actor column)."""

    EMPLOYER = "employer"
    WORKER = "worker"
    SYSTEM = "system"


class RequestTransition(enum.StrEnum):
    """Stable transition identifiers, used in durable occurrence keys."""

    SEND = "send"
    ACCEPT = "accept"
    REJECT = "reject"
    WITHDRAW = "withdraw"
    EXPIRE = "expire"


@dataclass(frozen=True, slots=True)
class RequestEdge:
    """One authorized request edge: from-state, to-state and the only actors."""

    transition: RequestTransition
    from_status: str
    to_status: str
    actors: frozenset[RequestActor]
    owner_prompt: str
    note: str = ""


#: The complete Prompt 12 request edge set. Presence here *is* authorization.
REQUEST_EDGES: Final[tuple[RequestEdge, ...]] = (
    RequestEdge(
        RequestTransition.ACCEPT,
        PENDING,
        ACCEPTED,
        frozenset({RequestActor.WORKER}),
        "12",
        "only the authoritative requested worker",
    ),
    RequestEdge(
        RequestTransition.REJECT,
        PENDING,
        REJECTED,
        frozenset({RequestActor.WORKER}),
        "12",
        "no Honour penalty, no reopening of history",
    ),
    RequestEdge(
        RequestTransition.WITHDRAW,
        PENDING,
        WITHDRAWN,
        frozenset({RequestActor.EMPLOYER}),
        "12",
        "only the owning employer, only while PENDING",
    ),
    RequestEdge(
        RequestTransition.EXPIRE,
        PENDING,
        EXPIRED,
        frozenset({RequestActor.SYSTEM}),
        "12",
        "deadline is authoritative even when the handler is late",
    ),
)

_BY_TRANSITION: Final[dict[RequestTransition, RequestEdge]] = {
    edge.transition: edge for edge in REQUEST_EDGES
}

#: Reason codes persisted on the request row (``job_requests`` has no reason
#: column, so the service records them on the job history and in the outbox).
REASON_SENT = "request.sent"
REASON_ACCEPTED = "request.accepted"
REASON_REJECTED = "request.rejected"
REASON_WITHDRAWN = "request.withdrawn"
REASON_EXPIRED = "request.expired"


def edge_for(transition: RequestTransition, current: str) -> RequestEdge:
    """Return the authorized edge, or refuse with a documented reason.

    The refusal is the same envelope every other module uses
    (:class:`~app.core.errors.InvalidStateTransition`) so a client sees one
    conflict shape regardless of which lifecycle refused it.
    """
    edge = _BY_TRANSITION[transition]
    if current != edge.from_status:
        raise InvalidStateTransition(
            details={
                "reason": "invalid_state_transition",
                "lifecycle": "job_request",
                "transition": transition.value,
                "current_status": current,
                "target_status": edge.to_status,
            }
        )
    return edge


def require_actor(edge: RequestEdge, actor: RequestActor) -> None:
    """Refuse an actor the edge does not authorize (defence in depth)."""
    if actor not in edge.actors:
        raise InvalidStateTransition(
            details={
                "reason": "invalid_state_transition",
                "lifecycle": "job_request",
                "transition": edge.transition.value,
                "actor": actor.value,
            }
        )


# --- booking assignment / reservation lifecycle ------------------------------

#: The assignment state a RECORD_ONLY acceptance creates: the commitment is
#: confirmed because no funding step exists in that mode (Part M4, D-12-05).
ASSIGNMENT_BOOKED: Final[str] = AssignmentStatus.BOOKED.value
#: The assignment state an ESCROW acceptance would create. Reserved for Prompt 14.
ASSIGNMENT_AWAITING_FUNDING: Final[str] = AssignmentStatus.ACCEPTED_AWAITING_FUNDING.value

#: Assignment states that occupy the job (the DB partial unique index uses the
#: same set; see ``uq_booking_assignments_active_job``).
ACTIVE_ASSIGNMENT_STATES: Final[frozenset[str]] = frozenset(
    {
        AssignmentStatus.ACCEPTED_AWAITING_FUNDING.value,
        AssignmentStatus.BOOKED.value,
        AssignmentStatus.IN_PROGRESS.value,
    }
)


class AssignmentTransition(enum.StrEnum):
    """Assignment edges a caller may ask this module for."""

    BOOK_RECORD_ONLY = "book_record_only"
    START_WORK = "start_work"
    COMPLETE = "complete"


#: Prompt 12 creates exactly one assignment edge, and only for RECORD_ONLY.
#: Prompt 15 adds the work-execution edges: the first recorded arrival starts
#: the assignment, and full terminal settlement completes it (from either
#: booked — a no-show-only assignment — or in_progress).
ASSIGNMENT_EDGES: Final[tuple[tuple[AssignmentTransition, str | None, str, str], ...]] = (
    (AssignmentTransition.BOOK_RECORD_ONLY, None, ASSIGNMENT_BOOKED, "12"),
    (
        AssignmentTransition.START_WORK,
        ASSIGNMENT_BOOKED,
        AssignmentStatus.IN_PROGRESS.value,
        "15",
    ),
    (
        AssignmentTransition.COMPLETE,
        ASSIGNMENT_BOOKED,
        AssignmentStatus.COMPLETED.value,
        "15",
    ),
    (
        AssignmentTransition.COMPLETE,
        AssignmentStatus.IN_PROGRESS.value,
        AssignmentStatus.COMPLETED.value,
        "15",
    ),
)

#: Declared, never reachable here. Each is refused with its owner prompt so no
#: caller can mistake an unimplemented financial/workflow step for success.
FUTURE_ASSIGNMENT_EDGES: Final[tuple[tuple[str, str, str], ...]] = (
    (ASSIGNMENT_AWAITING_FUNDING, ASSIGNMENT_BOOKED, "14"),
    (ASSIGNMENT_AWAITING_FUNDING, AssignmentStatus.EXPIRED.value, "14"),
    (ASSIGNMENT_AWAITING_FUNDING, AssignmentStatus.CANCELLED.value, "14"),
    (ASSIGNMENT_BOOKED, AssignmentStatus.CANCELLED.value, "14/15"),
)


def assignment_edge(transition: AssignmentTransition) -> tuple[str, str]:
    """Return ``(from_status, to_status)`` for a Prompt 12 assignment edge."""
    for candidate, from_status, to_status, owner in ASSIGNMENT_EDGES:
        if candidate is transition and owner == "12" and from_status is None:
            return (from_status or "", to_status)
    raise InvalidStateTransition(
        details={
            "reason": "invalid_state_transition",
            "lifecycle": "booking_assignment",
            "transition": transition.value,
        }
    )


def assignment_transition_for(from_status: str, to_status: str) -> AssignmentTransition:
    """Resolve one Prompt 15 assignment edge, or refuse with its owner prompt.

    Used by the work-execution lifecycle before it moves an assignment between
    booked/in_progress/completed, so the state table — not ad-hoc literals in
    the work module — remains the authorization authority.
    """
    for transition, source, target, _owner in ASSIGNMENT_EDGES:
        if source == from_status and target == to_status:
            return transition
    raise refuse_future_assignment(from_status, to_status)


def refuse_future_assignment(from_status: str, to_status: str) -> InvalidStateTransition:
    """Build the explicit forward-boundary refusal for a later prompt's edge."""
    owner = next(
        (
            prompt
            for source, target, prompt in FUTURE_ASSIGNMENT_EDGES
            if source == from_status and target == to_status
        ),
        None,
    )
    details: dict[str, object] = {
        "reason": "invalid_state_transition",
        "lifecycle": "booking_assignment",
        "current_status": from_status,
        "target_status": to_status,
    }
    if owner is not None:
        details["owner_prompt"] = owner
        details["boundary"] = "future_prompt_owned"
    return InvalidStateTransition(details=details)


def request_occurrence_key(transition: RequestTransition, request_id: uuid.UUID) -> str:
    """Durable occurrence identity for one request transition.

    Stable across retries and independent of the caller, exactly like Prompt 10's
    ``job`` occurrence keys: replaying the same logical operation derives the same
    key so the unique index rejects a second history row instead of inventing one.
    """
    return f"request:{request_id}:{transition.value}"


__all__ = [
    "ACCEPTED",
    "ACTIVE_ASSIGNMENT_STATES",
    "ANSWERED_STATES",
    "ASSIGNMENT_AWAITING_FUNDING",
    "ASSIGNMENT_BOOKED",
    "ASSIGNMENT_EDGES",
    "EXPIRED",
    "FUTURE_ASSIGNMENT_EDGES",
    "PENDING",
    "REASON_ACCEPTED",
    "REASON_EXPIRED",
    "REASON_REJECTED",
    "REASON_SENT",
    "REASON_WITHDRAWN",
    "REJECTED",
    "REQUEST_EDGES",
    "TERMINAL_STATES",
    "WITHDRAWN",
    "AssignmentTransition",
    "RequestActor",
    "RequestEdge",
    "RequestTransition",
    "assignment_edge",
    "assignment_transition_for",
    "edge_for",
    "refuse_future_assignment",
    "request_occurrence_key",
    "require_actor",
]
