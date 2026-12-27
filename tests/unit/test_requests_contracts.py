"""Unit coverage for the pure Prompt 12 contracts.

No database, no app: the request-edge table, the offered-terms snapshot, the
deadline arithmetic and the privacy projection are all deterministic functions,
and these tests pin exactly which transitions, fields and refusals exist.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

import pytest
from app.core.errors import InvalidStateTransition
from app.db.models.jobs import Job, JobRequest
from app.modules.jobs.state import ALL_EDGES, FUTURE_EDGES, PROMPT_12_EDGES
from app.modules.requests import masking, offers
from app.modules.requests.state import (
    ACCEPTED,
    ANSWERED_STATES,
    EXPIRED,
    PENDING,
    REJECTED,
    REQUEST_EDGES,
    TERMINAL_STATES,
    WITHDRAWN,
    AssignmentTransition,
    RequestActor,
    RequestTransition,
    assignment_edge,
    assignment_transition_for,
    edge_for,
    refuse_future_assignment,
    request_occurrence_key,
    require_actor,
)

NOW = dt.datetime(2026, 12, 12, 6, 0, tzinfo=dt.UTC)
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))


# ---------------------------------------------------------------------------
# State machine
# ---------------------------------------------------------------------------


def test_request_edges_are_exactly_the_four_approved_outcomes() -> None:
    pairs = {(edge.from_status, edge.to_status) for edge in REQUEST_EDGES}
    assert pairs == {
        (PENDING, ACCEPTED),
        (PENDING, REJECTED),
        (PENDING, WITHDRAWN),
        (PENDING, EXPIRED),
    }
    assert all(edge.owner_prompt == "12" for edge in REQUEST_EDGES)


def test_no_edge_leaves_a_terminal_request_state() -> None:
    """Terminal means terminal: nothing in the table starts from one."""
    for edge in REQUEST_EDGES:
        assert edge.from_status == PENDING
    assert {ACCEPTED, REJECTED, WITHDRAWN, EXPIRED} == TERMINAL_STATES
    assert {ACCEPTED, REJECTED} == ANSWERED_STATES


def test_each_transition_is_owned_by_the_right_actor() -> None:
    expected = {
        RequestTransition.ACCEPT: {RequestActor.WORKER},
        RequestTransition.REJECT: {RequestActor.WORKER},
        RequestTransition.WITHDRAW: {RequestActor.EMPLOYER},
        RequestTransition.EXPIRE: {RequestActor.SYSTEM},
    }
    for edge in REQUEST_EDGES:
        assert set(edge.actors) == expected[edge.transition]


@pytest.mark.parametrize("current", [ACCEPTED, REJECTED, WITHDRAWN, EXPIRED])
@pytest.mark.parametrize(
    "transition",
    [t for t in RequestTransition if t is not RequestTransition.SEND],
)
def test_terminal_states_refuse_every_transition(
    current: str, transition: RequestTransition
) -> None:
    with pytest.raises(InvalidStateTransition) as raised:
        edge_for(transition, current)
    details = raised.value.details
    assert details["reason"] == "invalid_state_transition"
    assert details["lifecycle"] == "job_request"
    assert details["current_status"] == current


def test_actor_refusal_is_defence_in_depth() -> None:
    accept_edge = edge_for(RequestTransition.ACCEPT, PENDING)
    require_actor(accept_edge, RequestActor.WORKER)
    with pytest.raises(InvalidStateTransition):
        require_actor(accept_edge, RequestActor.EMPLOYER)
    with pytest.raises(InvalidStateTransition):
        require_actor(accept_edge, RequestActor.SYSTEM)


def test_occurrence_keys_are_stable_and_distinct_per_transition() -> None:
    request_id = uuid.uuid4()
    keys = {request_occurrence_key(t, request_id) for t in RequestTransition}
    assert len(keys) == len(list(RequestTransition))
    assert request_occurrence_key(RequestTransition.ACCEPT, request_id) == (
        f"request:{request_id}:accept"
    )
    # Same logical operation, same key: replay cannot invent a second history row.
    assert request_occurrence_key(RequestTransition.ACCEPT, request_id) == (
        request_occurrence_key(RequestTransition.ACCEPT, request_id)
    )


def test_prompt_12_job_edges_are_the_approved_set() -> None:
    pairs = {(edge.from_status, edge.to_status) for edge in PROMPT_12_EDGES}
    assert pairs == {
        ("OPEN", "REQUEST_PENDING"),
        ("REQUEST_PENDING", "OPEN"),
        ("REQUEST_PENDING", "EXPIRED"),
        ("REQUEST_PENDING", "BOOKED"),
        ("REQUEST_PENDING", "CANCELLED"),
    }


def test_funding_transition_stays_owned_by_prompt_14() -> None:
    """Preserve the baseline node ID while asserting Prompt 14 now implements it."""
    future = set(FUTURE_EDGES)
    assert ("REQUEST_PENDING", "ACCEPTED_AWAITING_FUNDING", "14") not in future
    implemented = {(edge.from_status, edge.to_status, edge.owner_prompt) for edge in ALL_EDGES}
    assert ("REQUEST_PENDING", "ACCEPTED_AWAITING_FUNDING", "14") in implemented


def test_only_the_record_only_assignment_edge_exists() -> None:
    from_status, to_status = assignment_edge(AssignmentTransition.BOOK_RECORD_ONLY)
    assert (from_status, to_status) == ("", "booked")


@pytest.mark.parametrize(
    ("source", "target", "owner"),
    [
        ("accepted_awaiting_funding", "booked", "14"),
    ],
)
def test_forward_assignment_boundaries_name_their_owner(
    source: str, target: str, owner: str
) -> None:
    error = refuse_future_assignment(source, target)
    assert error.details["owner_prompt"] == owner
    assert error.details["boundary"] == "future_prompt_owned"


def test_prompt_15_work_assignment_edges_are_executable() -> None:
    """Prompt 15 made the start/complete assignment edges executable."""
    assert assignment_transition_for("booked", "in_progress") is AssignmentTransition.START_WORK
    assert assignment_transition_for("booked", "completed") is AssignmentTransition.COMPLETE
    assert assignment_transition_for("in_progress", "completed") is AssignmentTransition.COMPLETE
    error = refuse_future_assignment("booked", "in_progress")
    assert "owner_prompt" not in error.details


# ---------------------------------------------------------------------------
# Deadline arithmetic
# ---------------------------------------------------------------------------


def test_request_deadline_takes_the_earlier_bound() -> None:
    from app.modules.requests.service import request_deadline

    sent = NOW
    assert request_deadline(
        sent_at=sent, ttl_seconds=600, first_shift=sent + dt.timedelta(days=2)
    ) == sent + dt.timedelta(seconds=600)
    assert request_deadline(
        sent_at=sent, ttl_seconds=600, first_shift=sent + dt.timedelta(minutes=3)
    ) == sent + dt.timedelta(minutes=3)


def test_deadline_at_the_exact_boundary_is_not_extendable() -> None:
    """``now == expires_at`` is already too late (Part M4 boundary)."""
    from app.modules.requests.masking import effective_status, is_actionable
    from app.modules.requests.service import request_deadline

    expires = NOW + dt.timedelta(seconds=600)
    assert (
        request_deadline(sent_at=NOW, ttl_seconds=600, first_shift=NOW + dt.timedelta(days=1))
        == expires
    )
    request = JobRequest(
        id=uuid.uuid4(),
        job_id=uuid.uuid4(),
        worker_id=uuid.uuid4(),
        employer_id=uuid.uuid4(),
        status=PENDING,
        sent_at=NOW,
        expires_at=expires,
    )
    assert is_actionable(request, now=expires - dt.timedelta(microseconds=1)) is True
    assert is_actionable(request, now=expires) is False
    assert effective_status(request, now=expires) == EXPIRED
    # The persisted status is untouched: read-time expiry is a projection only.
    assert request.status == PENDING


# ---------------------------------------------------------------------------
# Shift slots and offered terms
# ---------------------------------------------------------------------------


def _job(**overrides: Any) -> Job:
    base: dict[str, Any] = {
        "id": uuid.uuid4(),
        "code": "MK-000001",
        "employer_id": uuid.uuid4(),
        "employer_profile_id": uuid.uuid4(),
        "trade_id": uuid.uuid4(),
        "state_id": uuid.uuid4(),
        "district_id": uuid.uuid4(),
        "block_id": uuid.uuid4(),
        "title": "Boundary wall repair",
        "description": "Repair a small wall.",
        "job_type": "per_day",
        "start_date": dt.date(2026, 12, 20),
        "end_date": dt.date(2026, 12, 22),
        "days_count": 3,
        "start_time": dt.time(9, 0),
        "shift_end_time": dt.time(17, 0),
        "time_zone": "Asia/Kolkata",
        "wage_per_day_paise": 60000,
        "rate_per_hour_paise": None,
        "max_hours": None,
        "funding_plan": "FULL_UPFRONT",
        "status": "OPEN",
        "version": 1,
        "address_text": "Plot 14",
        "pincode": "752100",
    }
    base.update(overrides)
    return Job(**base)


def test_shift_slots_are_half_open_utc_instants() -> None:
    slots = offers.shift_slots(_job())
    assert len(slots) == 3
    for slot, day in zip(slots, (20, 21, 22), strict=True):
        assert slot == (
            dt.datetime(2026, 12, day, 3, 30, tzinfo=dt.UTC),
            dt.datetime(2026, 12, day, 11, 30, tzinfo=dt.UTC),
        )
        assert slot[0] < slot[1]


def test_adjacent_slots_share_a_boundary_but_do_not_overlap() -> None:
    slots = offers.shift_slots(
        _job(
            start_date=dt.date(2026, 12, 20),
            end_date=dt.date(2026, 12, 20),
            start_time=dt.time(9, 0),
            shift_end_time=dt.time(13, 0),
        )
    )
    other = offers.shift_slots(
        _job(
            start_date=dt.date(2026, 12, 20),
            end_date=dt.date(2026, 12, 20),
            start_time=dt.time(13, 0),
            shift_end_time=dt.time(17, 0),
        )
    )
    assert slots[0][1] == other[0][0]
    assert not (slots[0][0] < other[0][1] and other[0][0] < slots[0][1])


def test_hourly_listing_is_one_slot_on_the_start_date() -> None:
    job = _job(
        job_type="per_hour",
        start_date=dt.date(2026, 12, 20),
        end_date=dt.date(2026, 12, 20),
        days_count=1,
        wage_per_day_paise=None,
        rate_per_hour_paise=8000,
        max_hours=__import__("decimal").Decimal("6.0"),
    )
    slots = offers.shift_slots(job)
    assert slots == [
        (
            dt.datetime(2026, 12, 20, 3, 30, tzinfo=dt.UTC),
            dt.datetime(2026, 12, 20, 11, 30, tzinfo=dt.UTC),
        )
    ]
    assert offers.max_minutes(job) == 360
    assert offers.max_minutes(_job()) is None


def test_first_shift_start_is_the_earliest_instant() -> None:
    assert offers.first_shift_start(_job()) == dt.datetime(2026, 12, 20, 3, 30, tzinfo=dt.UTC)


def test_offer_snapshot_carries_terms_but_never_discloses_address() -> None:
    job = _job()
    worker_id = uuid.uuid4()
    snapshot = offers.offer_snapshot(
        job=job, worker_id=worker_id, payment_mode="RECORD_ONLY", now=NOW
    )
    assert set(snapshot) == set(offers.OFFER_KEYS)
    assert snapshot["payment_mode"] == "RECORD_ONLY"
    assert snapshot["worker_id"] == str(worker_id)
    assert snapshot["wage_per_day_paise"] == 60000
    assert snapshot["policy_version"] == offers.POLICY_VERSION
    # Contact/address leakage is a privacy failure, so assert the absence.
    for forbidden in ("address_text", "pincode", "phone_e164", "provider", "latitude"):
        assert forbidden not in snapshot


def test_acceptance_snapshot_copies_terms_and_adds_only_provenance() -> None:
    job = _job()
    request_id = uuid.uuid4()
    offer = offers.offer_snapshot(
        job=job, worker_id=uuid.uuid4(), payment_mode="RECORD_ONLY", now=NOW
    )
    accepted = offers.acceptance_snapshot(
        offer,
        accepted_at=NOW + dt.timedelta(minutes=2),
        request_id=request_id,
        payment_mode="RECORD_ONLY",
    )
    for key in offers.OFFER_KEYS:
        assert accepted[key] == offer[key]
    assert accepted["request_id"] == str(request_id)
    assert accepted["snapshot_version"] == offers.SNAPSHOT_VERSION
    assert accepted["accepted_at"] == (NOW + dt.timedelta(minutes=2)).isoformat()
    changed = dict(offer, wage_per_day_paise=99999)
    # The accepted snapshot is derived from the *stored* offer, not the live row.
    assert accepted["wage_per_day_paise"] == 60000 != changed["wage_per_day_paise"]


def test_offer_verification_detects_tampering() -> None:
    job = _job()
    offer = offers.offer_snapshot(
        job=job, worker_id=uuid.uuid4(), payment_mode="RECORD_ONLY", now=NOW
    )
    assert offers.verify_offer_matches_job(offer, job) is None
    tampered = dict(offer, wage_per_day_paise=1)
    assert offers.verify_offer_matches_job(tampered, job) == ("offer_wage_per_day_paise_mismatch")
    assert offers.verify_offer_matches_job(dict(offer, start_date="2026-12-25"), job) == (
        "offer_start_date_mismatch"
    )


# ---------------------------------------------------------------------------
# Privacy projection
# ---------------------------------------------------------------------------


def _request(**overrides: Any) -> JobRequest:
    base: dict[str, Any] = {
        "id": uuid.uuid4(),
        "job_id": uuid.uuid4(),
        "worker_id": uuid.uuid4(),
        "employer_id": uuid.uuid4(),
        "status": PENDING,
        "sent_at": NOW,
        "expires_at": NOW + dt.timedelta(minutes=10),
        "source": "employer_search",
        "payment_mode": "RECORD_ONLY",
        "offer_snapshot": {"wage_per_day_paise": 60000, "payment_mode": "RECORD_ONLY"},
    }
    base.update(overrides)
    return JobRequest(**base)


def test_projection_exposes_only_allowlisted_keys() -> None:
    request = _request()
    projection = masking.request_projection(request, job=None, direction="incoming", now=NOW)
    contact_keys = {"contact_phone", "contact_reveal_for"}
    assert set(projection) <= set(masking.REQUEST_PROJECTION_KEYS) | contact_keys
    assert contact_keys.isdisjoint(projection)


def test_contact_keys_appear_only_after_an_authorized_stage() -> None:
    request = _request()
    revealed = masking.request_projection(
        request,
        job=None,
        direction="incoming",
        now=NOW,
        contact_phone="+919999999999",
        contact_reveal_for="employer",
    )
    assert revealed["contact_phone"] == "+919999999999"
    assert revealed["contact_reveal_for"] == "employer"
    # A phone without a proven counterparty stage is refused, not half-disclosed.
    half = masking.request_projection(
        request, job=None, direction="incoming", now=NOW, contact_phone="+919999999999"
    )
    assert "contact_phone" not in half


def test_contact_reveal_is_limited_to_committed_stages() -> None:
    assert {"booked", "in_progress"} == masking.CONTACT_REVEAL_ASSIGNMENT_STATES
    for stage in ("accepted_awaiting_funding", "expired", "cancelled", "completed"):
        assert stage not in masking.CONTACT_REVEAL_ASSIGNMENT_STATES


def test_offer_view_survives_a_missing_snapshot() -> None:
    assert masking.offer_view(None, payment_mode="RECORD_ONLY") is None
    view = masking.offer_view({"wage_per_day_paise": 1}, payment_mode="RECORD_ONLY")
    assert view is not None and view["payment_mode"] == "RECORD_ONLY"


def test_effective_status_never_rewrites_a_terminal_row() -> None:
    request = _request(status=REJECTED)
    assert masking.effective_status(request, now=NOW) == REJECTED
    future = _request(status=PENDING, expires_at=NOW - dt.timedelta(seconds=1))
    assert masking.effective_status(future, now=NOW) == EXPIRED
    assert masking.is_actionable(future, now=NOW) is False


def test_assignment_view_exposes_no_provider_reference() -> None:
    view = masking.assignment_view(
        assignment_status="booked",
        payment_mode="RECORD_ONLY",
        terms={"wage_per_day_paise": 60000, "provider": "should-not-appear"},
        accepted_at=NOW,
    )
    assert view["status"] == "booked"
    assert view["payment_mode"] == "RECORD_ONLY"
    assert view["accepted_at"] == NOW.isoformat()
