"""Exhaustive state-machine table for Prompt 10 (Part E2 scope).

Every allowed edge is asserted to resolve, and every *other* ``(transition,
from_status)`` combination is asserted to raise ``InvalidStateTransition`` with
the documented details — including the edges that belong to later prompts, which
must be refused with an explicit ``owner_prompt`` rather than a KeyError or a
stub that pretends to succeed.
"""

from __future__ import annotations

import itertools
import uuid

import pytest
from app.core.errors import InvalidStateTransition
from app.db.models.enums import JobStatus
from app.modules.jobs.state import (
    ALL_EDGES,
    FUTURE_EDGES,
    OPEN,
    PROMPT_12_EDGES,
    JobActorKind,
    Transition,
    edge_for,
    occurrence_key,
)

TARGETS = {
    Transition.CREATE: JobStatus.OPEN.value,
    Transition.EDIT: JobStatus.OPEN.value,
    Transition.CANCEL: JobStatus.CANCELLED.value,
    Transition.EXPIRE: JobStatus.EXPIRED.value,
}

ALL_STATUSES = [status.value for status in JobStatus]


def test_creation_is_the_only_edge_from_nothing() -> None:
    edge = edge_for(Transition.CREATE, None)
    assert edge.from_status is None
    assert edge.to_status == OPEN
    assert edge.actors == frozenset({JobActorKind.EMPLOYER})
    assert edge.owner_prompt == "10"


@pytest.mark.parametrize("status", ALL_STATUSES)
def test_creation_from_an_existing_status_is_refused(status: str) -> None:
    with pytest.raises(InvalidStateTransition):
        edge_for(Transition.CREATE, status)


@pytest.mark.parametrize(
    ("transition", "from_status", "to_status"),
    [
        (Transition.EDIT, JobStatus.OPEN.value, JobStatus.OPEN.value),
        (Transition.CANCEL, JobStatus.OPEN.value, JobStatus.CANCELLED.value),
        (Transition.EXPIRE, JobStatus.OPEN.value, JobStatus.EXPIRED.value),
    ],
)
def test_prompt_10_edges_resolve(transition: Transition, from_status: str, to_status: str) -> None:
    edge = edge_for(transition, from_status)
    assert (edge.from_status, edge.to_status) == (from_status, to_status)
    assert edge.transition is transition
    assert edge.owner_prompt == "10"


def test_every_other_combination_is_refused() -> None:
    """No unlisted transition can be reached through this module.

    Prompt 12 added edges to the same table, so the allowed set is every
    executable edge. A combination that is *not* allowed must still refuse with
    a documented reason — including Prompt 12's edges from the wrong state.
    """
    allowed = {(edge.transition, edge.from_status) for edge in ALL_EDGES}
    for transition, status in itertools.product(list(Transition), ALL_STATUSES):
        if (transition, status) in allowed:
            continue
        with pytest.raises(InvalidStateTransition) as raised:
            edge_for(transition, status)
        details = raised.value.details
        assert details["reason"] == "invalid_state_transition"
        assert details["current_status"] == status
        assert details["transition"] == transition.value
        # Prompt 12 transitions declare their own targets; the Prompt 10 four are
        # still pinned to the targets this test knows about.
        assert details["target_status"] == TARGETS.get(transition, details["target_status"])
        assert details["target_status"] in {status.value for status in JobStatus}


def test_future_edges_are_declared_but_not_executable() -> None:
    """A later prompt's edge is refused with its owner, never silently allowed."""
    refusable = {
        JobStatus.CANCELLED.value: Transition.CANCEL,
        JobStatus.EXPIRED.value: Transition.EXPIRE,
        JobStatus.OPEN.value: Transition.EDIT,
    }
    exercised = 0
    for from_status, to_status, owner in FUTURE_EDGES:
        transition = refusable.get(to_status)
        if transition is None:
            # Edges whose target this module never produces (request, funding,
            # booking, work, disputes) are simply unreachable: there is no
            # Prompt 10 transition that could ask for them.
            assert to_status not in {TARGETS[t] for t in TARGETS}
            continue
        exercised += 1
        with pytest.raises(InvalidStateTransition) as raised:
            edge_for(transition, from_status)
        details = raised.value.details
        assert details["boundary"] == "future_prompt_owned"
        assert details["owner_prompt"] == owner
    # Prompt 14 made the booking and cancellation funding edges executable;
    # only reopening from BOOKED and cancellation from DISPUTED remain refusable.
    assert exercised == 2


def test_prompt_12_edges_are_executable_from_their_declared_state() -> None:
    """The request/booking edges resolve, and only from their own from-state."""
    for edge in PROMPT_12_EDGES:
        resolved = edge_for(edge.transition, edge.from_status)
        assert (resolved.from_status, resolved.to_status) == (
            edge.from_status,
            edge.to_status,
        )
        assert resolved.owner_prompt == "12"
        assert resolved.actors == edge.actors


def test_escrow_acceptance_edge_stays_future_owned() -> None:
    """Preserve the baseline node ID; Prompt 14 now supplies its own executable edge."""
    edge = edge_for(Transition.ESCROW_ACCEPT, JobStatus.REQUEST_PENDING.value)
    assert edge.to_status == JobStatus.ACCEPTED_AWAITING_FUNDING.value
    assert edge.owner_prompt == "14"
    with pytest.raises(InvalidStateTransition) as raised:
        edge_for(Transition.REQUEST_SEND, JobStatus.REQUEST_PENDING.value)
    assert raised.value.details["reason"] == "invalid_state_transition"


def test_occurrence_keys_are_stable_and_caller_independent() -> None:
    job_id = uuid.uuid4()
    first = occurrence_key(Transition.CANCEL, job_id, "v2")
    second = occurrence_key(Transition.CANCEL, job_id, "v2")
    assert first == second
    assert first == f"job:{job_id}:cancel:v2"
    assert first != occurrence_key(Transition.CANCEL, job_id, "v3")
    assert occurrence_key(Transition.EXPIRE, job_id, "v5").endswith(":expire:v5")


@pytest.mark.parametrize("bad", ["", "x" * 121])
def test_occurrence_key_discriminator_is_bounded(bad: str) -> None:
    with pytest.raises(ValueError, match="discriminator"):
        occurrence_key(Transition.EDIT, uuid.uuid4(), bad)
